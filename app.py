import base64
import calendar
import csv
import io
import json
import os
import random
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

import requests
from flask import Flask, Response, flash, redirect, render_template, request, session, url_for
from sqlalchemy import extract, func
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from models import (
    Announcement,
    Contribution,
    Feedback,
    Loan,
    PaymentTransaction,
    Setting,
    User,
    db,
)

basedir = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'your-secret-key')

# Explicitly point to the 'instance' folder so sacco.db persists across git pulls and updates
instance_dir = os.path.join(basedir, 'instance')
os.makedirs(instance_dir, exist_ok=True)
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
    'DATABASE_URL', 'sqlite:///' + os.path.join(instance_dir, 'sacco.db')
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

UPLOAD_FOLDER = 'static/uploads'
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(os.path.join(app.root_path, UPLOAD_FOLDER), exist_ok=True)

db.init_app(app)

ALLOWED_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg', 'docx', 'txt', 'gif'}

LEADERSHIP_ROLES = [
    'Chairman and Finance',
    'HR & Secretary Manager',
    'ICT Director',
]

MANUAL_ACCOUNT_TYPES = [
    'Weekly Contribution',
    'Personal Savings',
    'Loan Repayment',
    'Collateral Damage',
    'Wallet Top-up',
]

DEFAULT_REMOTE_ACCESS_PASS = os.environ.get('ADMIN_REMOTE_ACCESS_PASSWORD', 'admin123')

WEEKLY_RATE = 150.0        # 150 KES per week
COLLATERAL_RATE = 50.0     # 50 KES every 2 weeks
WEEKLY_FINE = 50.0         # After Sunday 23:59
MONTHLY_FINE = 150.0       # After last day of month 23:59

MINI_STATEMENT_PERIODS = {
    '1m': ('Last 1 Month', 30),
    '2m': ('Last 2 Months', 61),
    '4m': ('Last 4 Months', 122),
    '6m': ('Last 6 Months', 183),
}


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_mail_credentials():
    sender_email = os.environ.get('MAIL_USERNAME', 'welimodavid781@gmail.com')
    sender_password = os.environ.get('MAIL_PASSWORD', '').strip()
    return sender_email, sender_password


def send_email_message(recipient_emails, subject, body):
    sender_email, sender_password = get_mail_credentials()
    if not sender_password:
        raise RuntimeError('MAIL_PASSWORD environment variable is not configured.')

    recipients = [r for r in recipient_emails if r]
    if not recipients:
        return

    msg = MIMEText(body)
    msg['Subject'] = subject
    msg['From'] = sender_email
    msg['To'] = ', '.join(recipients)

    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=20) as server:
        server.login(sender_email, sender_password)
        server.sendmail(sender_email, recipients, msg.as_string())


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def get_min_weekly_amount():
    setting = Setting.query.filter_by(key='min_weekly_contribution').first()
    if setting:
        try:
            return float(setting.value)
        except ValueError:
            return WEEKLY_RATE
    return WEEKLY_RATE


def get_mpesa_till_number():
    setting = Setting.query.filter_by(key='mpesa_till_number').first()
    return setting.value.strip() if setting and setting.value else ''


def get_mpesa_shortcode():
    setting = Setting.query.filter_by(key='mpesa_business_shortcode').first()
    val = setting.value.strip() if setting and setting.value else ''
    return val or get_mpesa_till_number()


def is_stk_push_enabled():
    return bool(get_mpesa_till_number())


def get_remote_access_password_hash():
    setting = Setting.query.filter_by(key='remote_access_password_hash').first()
    if setting and setting.value:
        return setting.value
    hashed = generate_password_hash(DEFAULT_REMOTE_ACCESS_PASS, method='scrypt')
    if not setting:
        setting = Setting(key='remote_access_password_hash', value=hashed)
        db.session.add(setting)
    else:
        setting.value = hashed
    db.session.commit()
    return hashed


def verify_remote_access_password(provided_password):
    if not provided_password:
        return False
    stored_hash = get_remote_access_password_hash()
    return check_password_hash(stored_hash, provided_password)


def format_kenya_phone(phone):
    cleaned = ''.join(ch for ch in str(phone or '') if ch.isdigit())
    if cleaned.startswith('0') and len(cleaned) == 10:
        return '254' + cleaned[1:]
    if cleaned.startswith('254') and len(cleaned) == 12:
        return cleaned
    return None


def get_mpesa_access_token():
    consumer_key = os.environ.get('MPESA_CONSUMER_KEY', '').strip()
    consumer_secret = os.environ.get('MPESA_CONSUMER_SECRET', '').strip()
    if not consumer_key or not consumer_secret:
        return None, 'M-Pesa API keys are not configured yet.'

    env = os.environ.get('MPESA_ENV', 'sandbox').lower()
    base_url = 'https://api.safaricom.co.ke' if env == 'production' else 'https://sandbox.safaricom.co.ke'
    url = f'{base_url}/oauth/v1/generate?grant_type=client_credentials'

    try:
        res = requests.get(url, auth=(consumer_key, consumer_secret), timeout=15)
        res.raise_for_status()
        token = res.json().get('access_token')
        if not token:
            return None, 'Failed to obtain M-Pesa access token.'
        return token, None
    except Exception as e:
        return None, f'M-Pesa auth error: {e}'


def trigger_stk_push(
    phone_number,
    amount,
    user_id=None,
    purpose='contribution',
    contribution_ids=None,
    account_reference='SACCO',
    transaction_desc='SACCO Payment',
):
    till_number = get_mpesa_till_number()
    if not till_number:
        return False, 'No Till Number is configured yet. Set it in Admin Panel once ready.', None

    shortcode = get_mpesa_shortcode()

    formatted_phone = format_kenya_phone(phone_number)
    if not formatted_phone:
        return False, 'Invalid phone number format. Use 07XXXXXXXX or 2547XXXXXXXX.', None

    passkey = os.environ.get('MPESA_PASSKEY', '').strip()
    callback_url = os.environ.get('MPESA_CALLBACK_URL', '').strip()
    if not passkey or not callback_url:
        return False, 'M-Pesa Passkey or Callback URL is not configured yet.', None

    token, auth_err = get_mpesa_access_token()
    if auth_err:
        return False, auth_err, None

    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    password_raw = f'{shortcode}{passkey}{timestamp}'.encode('utf-8')
    password = base64.b64encode(password_raw).decode('utf-8')

    env = os.environ.get('MPESA_ENV', 'sandbox').lower()
    base_url = 'https://api.safaricom.co.ke' if env == 'production' else 'https://sandbox.safaricom.co.ke'
    stk_url = f'{base_url}/mpesa/stkpush/v1/processrequest'

    payload = {
        'BusinessShortCode': shortcode,
        'Password': password,
        'Timestamp': timestamp,
        'TransactionType': 'CustomerPayBillOnline',
        'Amount': max(1, int(round(float(amount)))),
        'PartyA': formatted_phone,
        'PartyB': till_number,
        'PhoneNumber': formatted_phone,
        'CallBackURL': callback_url,
        'AccountReference': str(account_reference)[:12],
        'TransactionDesc': str(transaction_desc)[:13],
    }

    try:
        res = requests.post(
            stk_url,
            json=payload,
            headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
            timeout=20,
        )
        data = res.json()
        if str(data.get('ResponseCode')) == '0':
            checkout_id = data.get('CheckoutRequestID')
            merchant_id = data.get('MerchantRequestID')
            if checkout_id and user_id:
                tx = PaymentTransaction(
                    user_id=user_id,
                    purpose=purpose,
                    contribution_ids_json=json.dumps(contribution_ids or []),
                    amount=float(amount),
                    phone_number=formatted_phone,
                    checkout_request_id=checkout_id,
                    merchant_request_id=merchant_id,
                    status='Pending',
                    result_desc=data.get('ResponseDescription', 'STK Push initiated'),
                )
                db.session.add(tx)
                db.session.commit()
            return True, 'STK Push sent! Check your phone and enter your M-Pesa PIN.', checkout_id
        err_msg = data.get('errorMessage') or data.get('ResponseDescription') or 'STK Push failed.'
        return False, err_msg, None
    except Exception as e:
        return False, f'STK Push request error: {e}', None


def _fine_value(contrib):
    return float(contrib.fine_amount) if (contrib.fine_amount and contrib.fine_amount > 0) else float(contrib.amount or 0.0)


def get_cumulative_unpaid_fines(user_id):
    rows = Contribution.query.filter_by(user_id=user_id, account_type='Defaulter Fine').filter(
        Contribution.status != 'Approved'
    ).all()
    return round(sum(_fine_value(r) for r in rows), 2)


def _settle_unpaid_fines_for_user(user_id, amount_paid):
    remaining = round(float(amount_paid or 0.0), 2)
    if remaining <= 0:
        return 0.0
    unpaid_rows = Contribution.query.filter_by(
        user_id=user_id, account_type='Defaulter Fine'
    ).filter(Contribution.status != 'Approved').order_by(Contribution.date_made.asc()).all()

    settled = 0.0
    for row in unpaid_rows:
        if remaining <= 0:
            break
        val = _fine_value(row)
        if val <= remaining:
            remaining = round(remaining - val, 2)
            settled = round(settled + val, 2)
            row.status = 'Approved'
        else:
            leftover = round(val - remaining, 2)
            settled = round(settled + remaining, 2)
            row.fine_amount = leftover
            row.amount = leftover
            remaining = 0.0
    return settled


def _period_key_for_deadline(package, period_end):
    if package == 'monthly':
        return f'monthly-{period_end.year}-{period_end.month:02d}'
    iso_year, iso_week, _ = period_end.isocalendar()
    return f'weekly-{iso_year}-W{iso_week:02d}'


def accrue_overdue_fines_for_user(user, now=None):
    if not user or user.username == 'admin':
        return 0.0
    now = now or datetime.now()
    pkg = user.contribution_package or 'weekly'
    created_total = 0.0

    existing_fines = Contribution.query.filter_by(
        user_id=user.id, account_type='Defaulter Fine'
    ).all()
    existing_methods = {f.payment_method for f in existing_fines if f.payment_method}

    if pkg == 'monthly':
        cursor = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        for _ in range(6):
            prev_end = cursor - timedelta(seconds=1)
            cursor = prev_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            key = _period_key_for_deadline('monthly', prev_end)
            if key in existing_methods:
                continue
            period_start = prev_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            paid_in_period = db.session.query(func.coalesce(func.sum(Contribution.amount), 0.0)).filter(
                Contribution.user_id == user.id,
                Contribution.status == 'Approved',
                Contribution.account_type.in_(['Package Contribution', 'Weekly Contribution']),
                Contribution.date_made >= period_start,
                Contribution.date_made <= prev_end,
            ).scalar() or 0.0
            if float(paid_in_period) < WEEKLY_RATE:
                db.session.add(Contribution(
                    user_id=user.id,
                    payment_method=key,
                    account_type='Defaulter Fine',
                    amount=MONTHLY_FINE,
                    fine_amount=MONTHLY_FINE,
                    status='Pending',
                    date_made=prev_end,
                ))
                existing_methods.add(key)
                created_total += MONTHLY_FINE
    else:
        days_since_sunday = (now.weekday() + 1) % 7
        last_sunday_end = (now - timedelta(days=days_since_sunday)).replace(
            hour=23, minute=59, second=59, microsecond=0
        )
        if now <= last_sunday_end:
            last_sunday_end = last_sunday_end - timedelta(days=7)

        for i in range(8):
            week_end = last_sunday_end - timedelta(weeks=i)
            key = _period_key_for_deadline('weekly', week_end)
            if key in existing_methods:
                continue
            week_start = (week_end - timedelta(days=6)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            paid_in_week = db.session.query(func.coalesce(func.sum(Contribution.amount), 0.0)).filter(
                Contribution.user_id == user.id,
                Contribution.status == 'Approved',
                Contribution.account_type.in_(['Package Contribution', 'Weekly Contribution']),
                Contribution.date_made >= week_start,
                Contribution.date_made <= week_end,
            ).scalar() or 0.0
            if float(paid_in_week) < WEEKLY_RATE:
                db.session.add(Contribution(
                    user_id=user.id,
                    payment_method=key,
                    account_type='Defaulter Fine',
                    amount=WEEKLY_FINE,
                    fine_amount=WEEKLY_FINE,
                    status='Pending',
                    date_made=week_end,
                ))
                existing_methods.add(key)
                created_total += WEEKLY_FINE

    if created_total > 0:
        db.session.commit()
    return created_total


def _approve_single_contribution(contrib):
    if not contrib or contrib.status == 'Approved':
        return

    if contrib.account_type == 'Defaulter Fine':
        contrib.status = 'Approved'
        return

    if contrib.account_type == 'Wallet Top-up':
        contrib.status = 'Approved'
        user = db.session.get(User, contrib.user_id)
        if user:
            user.wallet_balance = round((user.wallet_balance or 0.0) + contrib.amount, 2)
        return

    if contrib.account_type == 'Loan Repayment':
        user_id = contrib.user_id
        approved_loans = Loan.query.filter_by(user_id=user_id, status='Approved').all()
        total_loans = sum(l.amount for l in approved_loans)

        other_repayments = Contribution.query.filter_by(
            user_id=user_id, account_type='Loan Repayment', status='Approved'
        ).filter(Contribution.id != contrib.id).all()
        total_repaid = sum(c.amount for c in other_repayments)

        remaining_balance = total_loans - total_repaid

        if contrib.amount > remaining_balance and remaining_balance >= 0:
            valid_repay = remaining_balance
            excess = contrib.amount - valid_repay

            if valid_repay > 0:
                contrib.amount = valid_repay
                contrib.status = 'Approved'
            else:
                contrib.status = 'Declined'
                if contrib.payment_method == 'Wallet':
                    user = db.session.get(User, user_id)
                    if user:
                        user.wallet_balance = round((user.wallet_balance or 0.0) + contrib.amount, 2)

            if excess > 0:
                savings_amt = excess * 0.60
                collateral_amt = excess * 0.40
                if savings_amt > 0:
                    db.session.add(Contribution(
                        user_id=user_id,
                        payment_method=contrib.payment_method,
                        account_type='Personal Savings',
                        amount=savings_amt,
                        status='Approved',
                    ))
                if collateral_amt > 0:
                    db.session.add(Contribution(
                        user_id=user_id,
                        payment_method=contrib.payment_method,
                        account_type='Collateral Damage',
                        amount=collateral_amt,
                        status='Approved',
                    ))
        else:
            contrib.status = 'Approved'
    else:
        contrib.status = 'Approved'


def get_month_end_lock_time(now=None):
    now = now or datetime.now()
    last_day = calendar.monthrange(now.year, now.month)[1]
    return now.replace(
        year=now.year, month=now.month, day=last_day,
        hour=23, minute=59, second=59, microsecond=0
    )


def can_change_package(user, now=None):
    now = now or datetime.now()
    if user.package_locked_until and now <= user.package_locked_until:
        return False, user.package_locked_until
    return True, None


def get_next_deadline(package, now=None):
    now = now or datetime.now()
    if package == 'monthly':
        deadline = get_month_end_lock_time(now)
        if now > deadline:
            next_year = now.year + (1 if now.month == 12 else 0)
            next_month = 1 if now.month == 12 else now.month + 1
            next_last_day = calendar.monthrange(next_year, next_month)[1]
            deadline = now.replace(
                year=next_year, month=next_month, day=next_last_day,
                hour=23, minute=59, second=59, microsecond=0
            )
        return deadline

    days_until_sunday = (6 - now.weekday()) % 7
    deadline = (now + timedelta(days=days_until_sunday)).replace(
        hour=23, minute=59, second=59, microsecond=0
    )
    if now > deadline:
        deadline = deadline + timedelta(days=7)
    return deadline


def get_deadline_info(package, now=None):
    now = now or datetime.now()
    deadline = get_next_deadline(package, now)
    remaining_seconds = max(0, int((deadline - now).total_seconds()))
    within_24h = 0 < remaining_seconds <= 86400
    days_left = max(0, (deadline.date() - now.date()).days)
    return {
        'package': package,
        'deadline_iso': deadline.strftime('%Y-%m-%dT%H:%M:%S'),
        'deadline_display': deadline.strftime('%a, %d %b %Y %H:%M:%S'),
        'remaining_seconds': remaining_seconds,
        'within_24h': within_24h,
        'days_left': days_left,
    }


def is_past_deadline(package, now=None):
    now = now or datetime.now()
    if package == 'monthly':
        last_day = calendar.monthrange(now.year, now.month)[1]
        deadline = now.replace(
            year=now.year, month=now.month, day=last_day,
            hour=23, minute=59, second=59, microsecond=0
        )
        return now > deadline

    days_since_sunday = (now.weekday() + 1) % 7
    last_sunday_deadline = (now - timedelta(days=days_since_sunday)).replace(
        hour=23, minute=59, second=59, microsecond=0
    )
    return now > last_sunday_deadline


def calculate_fine(package, now=None):
    if not is_past_deadline(package, now):
        return 0.0
    return MONTHLY_FINE if package == 'monthly' else WEEKLY_FINE


def split_payment(amount_paid, weeks_count, package, now=None, cumulative_unpaid_fines=0.0):
    weeks = max(1, int(weeks_count))
    weekly_due = weeks * WEEKLY_RATE
    collateral_due = (weeks // 2) * COLLATERAL_RATE
    current_period_fine = calculate_fine(package, now)
    fine_due = round(max(float(cumulative_unpaid_fines or 0.0), current_period_fine), 2)

    total_expected = weekly_due + collateral_due + fine_due
    extra_to_wallet = max(0.0, round(amount_paid - total_expected, 2))

    return {
        'weekly_amount': weekly_due,
        'collateral_amount': collateral_due,
        'fine_amount': fine_due,
        'wallet_amount': extra_to_wallet,
        'total_expected': total_expected,
    }


def record_split_contribution(user, amount_paid, weeks_count=1, payment_method='Mpesa', status='Pending'):
    accrue_overdue_fines_for_user(user)
    pkg = user.contribution_package or 'weekly'
    cumulative_unpaid = get_cumulative_unpaid_fines(user.id)
    split = split_payment(amount_paid, weeks_count, pkg, cumulative_unpaid_fines=cumulative_unpaid)

    if amount_paid < split['total_expected']:
        return None, [], f"Minimum required (including cumulative fines) is {split['total_expected']:.2f} KES."

    entries = []
    if split['weekly_amount'] > 0:
        entries.append(Contribution(
            user_id=user.id,
            payment_method=payment_method,
            amount=split['weekly_amount'],
            account_type='Weekly Contribution',
            status=status,
        ))
    if split['collateral_amount'] > 0:
        entries.append(Contribution(
            user_id=user.id,
            payment_method=payment_method,
            amount=split['collateral_amount'],
            account_type='Collateral Damage',
            status=status,
        ))
    if split['fine_amount'] > 0:
        if status == 'Approved':
            _settle_unpaid_fines_for_user(user.id, split['fine_amount'])
        entries.append(Contribution(
            user_id=user.id,
            payment_method=payment_method,
            amount=split['fine_amount'],
            account_type='Defaulter Fine',
            fine_amount=split['fine_amount'],
            status=status,
        ))
    if split['wallet_amount'] > 0:
        entries.append(Contribution(
            user_id=user.id,
            payment_method=payment_method,
            amount=split['wallet_amount'],
            account_type='Wallet Top-up',
            status=status,
        ))
        if status == 'Approved':
            user.wallet_balance = (user.wallet_balance or 0.0) + split['wallet_amount']

    db.session.add_all(entries)
    db.session.commit()
    return split, [e.id for e in entries], None


def is_contribution_late(package='weekly'):
    return is_past_deadline(package)


def update_user_balances(user_id):
    user = db.session.get(User, user_id)
    if user:
        approved = Contribution.query.filter_by(user_id=user_id, status='Approved').all()
        user.weekly_balance = sum(c.amount for c in approved if c.account_type == 'Weekly Contribution')
        user.savings_balance = sum(c.amount for c in approved if c.account_type == 'Personal Savings')
        user.loan_repayment_balance = sum(c.amount for c in approved if c.account_type == 'Loan Repayment')
        user.collateral_balance = sum(c.amount for c in approved if c.account_type == 'Collateral Damage')
        db.session.commit()


def get_loans_for_user(user_id):
    user_loans = Loan.query.filter_by(user_id=user_id).order_by(Loan.date_submitted.asc()).all()
    total_repaid = sum(
        c.amount for c in Contribution.query.filter_by(
            user_id=user_id, account_type='Loan Repayment', status='Approved'
        ).all()
    )
    rem_rep = total_repaid
    processed = []
    for loan in user_loans:
        if loan.status == 'Approved':
            paid = min(loan.amount, rem_rep)
            rem_rep -= paid
            rem_bal = loan.amount - paid
        else:
            paid = 0.0
            rem_bal = loan.amount
        processed.append({
            'id': loan.id,
            'date_submitted': loan.date_submitted,
            'amount': loan.amount,
            'paid_so_far': paid,
            'remaining_balance': rem_bal,
            'status': loan.status,
        })
    return list(reversed(processed))


def get_all_admin_loans():
    loans_list = []
    users = User.query.all()
    for user in users:
        user_loans = Loan.query.filter_by(user_id=user.id).order_by(Loan.date_submitted.asc()).all()
        total_repaid = sum(
            c.amount for c in Contribution.query.filter_by(
                user_id=user.id, account_type='Loan Repayment', status='Approved'
            ).all()
        )
        rem_rep = total_repaid
        for loan in user_loans:
            if loan.status == 'Approved':
                paid = min(loan.amount, rem_rep)
                rem_rep -= paid
                rem_bal = loan.amount - paid
            else:
                paid = 0.0
                rem_bal = loan.amount
            loans_list.append({
                'id': loan.id,
                'user': user,
                'date_submitted': loan.date_submitted,
                'amount': loan.amount,
                'paid_so_far': paid,
                'remaining_balance': rem_bal,
                'status': loan.status,
            })
    loans_list.sort(key=lambda x: x['date_submitted'], reverse=True)
    return loans_list


def is_impersonating():
    return bool(session.get('admin_user_id') and session.get('user_id') != session.get('admin_user_id'))


def is_ajax_request():
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )


def parse_optional_datetime(date_str):
    date_str = (date_str or '').strip()
    if not date_str:
        return datetime.now()
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


with app.app_context():
    db.create_all()
    existing_admin = User.query.filter_by(username='admin').first()
    if not existing_admin:
        admin_pass = os.environ.get('ADMIN_PASSWORD', '123')
        admin_email = os.environ.get('ADMIN_EMAIL', 'admin@sacco.com')
        hashed_pw = generate_password_hash(admin_pass, method='scrypt')
        new_admin = User(
            username='admin',
            email=admin_email,
            phone_number='0700000000',
            password=hashed_pw,
            role='System Admin',
        )
        db.session.add(new_admin)
        db.session.commit()

    default_setting = Setting.query.filter_by(key='min_weekly_contribution').first()
    if not default_setting:
        db.session.add(Setting(key='min_weekly_contribution', value=str(WEEKLY_RATE)))
        db.session.commit()

    till_setting = Setting.query.filter_by(key='mpesa_till_number').first()
    if not till_setting:
        db.session.add(Setting(key='mpesa_till_number', value=''))
        db.session.commit()

    shortcode_setting = Setting.query.filter_by(key='mpesa_business_shortcode').first()
    if not shortcode_setting:
        db.session.add(Setting(key='mpesa_business_shortcode', value=''))
        db.session.commit()

    remote_pass_setting = Setting.query.filter_by(key='remote_access_password_hash').first()
    if not remote_pass_setting:
        db.session.add(Setting(
            key='remote_access_password_hash',
            value=generate_password_hash(DEFAULT_REMOTE_ACCESS_PASS, method='scrypt'),
        ))
        db.session.commit()


@app.route('/')
def index():
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        user = User.query.filter_by(username=username).first()

        if user and check_password_hash(user.password, password):
            session.pop('admin_user_id', None)
            session['user_id'] = user.id
            flash('Logged in successfully!')
            return redirect(url_for('dashboard'))

        flash('Invalid username or password.')

    return render_template('login.html')


@app.route('/admin/remote_access_password', methods=['POST'])
def update_remote_access_password():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    actor_id = session.get('admin_user_id') or session.get('user_id')
    actor = db.session.get(User, actor_id)
    if not actor or actor.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    new_pass = request.form.get('new_remote_password') or ''
    confirm_pass = request.form.get('confirm_remote_password') or ''

    if len(new_pass) < 4:
        flash('Remote access button password must be at least 4 characters.')
        return redirect(url_for('admin'))

    if new_pass != confirm_pass:
        flash('Remote access passwords do not match.')
        return redirect(url_for('admin'))

    hashed = generate_password_hash(new_pass, method='scrypt')
    setting = Setting.query.filter_by(key='remote_access_password_hash').first()
    if not setting:
        setting = Setting(key='remote_access_password_hash', value=hashed)
        db.session.add(setting)
    else:
        setting.value = hashed
    db.session.commit()

    flash('Remote access button password updated. Member account passwords were not changed.')
    return redirect(url_for('admin'))


@app.route('/admin/impersonate', methods=['POST'])
@app.route('/admin/impersonate/<int:user_id>', methods=['POST'])
def admin_impersonate(user_id=None):
    if 'user_id' not in session:
        return redirect(url_for('login'))

    actor_id = session.get('admin_user_id') or session.get('user_id')
    actor = db.session.get(User, actor_id)
    if not actor or actor.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    target_raw = user_id if user_id is not None else request.form.get('user_id')
    remote_password = request.form.get('remote_access_password') or ''

    if not verify_remote_access_password(remote_password):
        flash('Incorrect remote access password. Please enter the remote-access button password.')
        return redirect(url_for('admin'))

    try:
        target_id = int(target_raw)
    except (ValueError, TypeError):
        flash('Please select a valid member account.')
        return redirect(url_for('admin'))

    target_user = User.query.get_or_404(target_id)
    if target_user.id == actor.id:
        session.pop('admin_user_id', None)
        session['user_id'] = actor.id
        return redirect(url_for('admin'))

    session['admin_user_id'] = actor.id
    session['user_id'] = target_user.id
    flash(f"Remote session active: viewing {target_user.username}'s dashboard.")
    return redirect(url_for('dashboard'))


@app.route('/admin/exit_impersonate', methods=['POST'])
def admin_exit_impersonate():
    admin_id = session.get('admin_user_id')
    if not admin_id:
        return redirect(url_for('dashboard'))

    admin_user = db.session.get(User, admin_id)
    session.pop('admin_user_id', None)
    if admin_user:
        session['user_id'] = admin_user.id
        flash('Exited member dashboard and returned to Admin Panel.')
        return redirect(url_for('admin'))

    session.pop('user_id', None)
    return redirect(url_for('login'))


@app.route('/set_package', methods=['POST'])
def set_package():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    now = datetime.now()
    allowed, lock_until = can_change_package(user, now)
    if not allowed and not is_impersonating():
        flash(
            f"Package changes are locked until the month completes ({lock_until.strftime('%Y-%m-%d %H:%M')})."
        )
        return redirect(url_for('dashboard'))

    package = request.form.get('package')
    if package not in ('weekly', 'monthly'):
        flash('Invalid contribution package.')
        return redirect(url_for('dashboard'))

    user.contribution_package = package
    user.package_locked_until = get_month_end_lock_time(now)
    db.session.commit()
    flash(
        f"Contribution package updated to {package.capitalize()}. "
        f"You cannot change it again until after {user.package_locked_until.strftime('%Y-%m-%d %H:%M')}."
    )
    return redirect(url_for('dashboard'))


@app.route('/mini_statement')
def mini_statement():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))
    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))

    period_key = request.args.get('period', '1m')
    if period_key not in MINI_STATEMENT_PERIODS:
        period_key = '1m'

    period_label, days_back = MINI_STATEMENT_PERIODS[period_key]
    now = utc_now()
    cutoff = now - timedelta(days=days_back)

    rows = [
        c for c in Contribution.query.filter(
            Contribution.user_id == user.id,
            Contribution.date_made >= cutoff,
            Contribution.date_made <= now,
        ).order_by(Contribution.date_made.desc()).all()
        if c.account_type != 'Defaulter Fine'
    ]

    if request.args.get('download') == 'csv':
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(['Date', 'Account Type', 'Payment Method', 'Amount (KES)', 'Status'])
        for c in rows:
            writer.writerow([
                c.date_made.strftime('%Y-%m-%d %H:%M'),
                c.account_type,
                c.payment_method,
                f'{c.amount:.2f}',
                c.status,
            ])
        filename = f'mini_statement_{user.username}_{period_key}.csv'
        return Response(
            buf.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition': f'attachment; filename={filename}'},
        )

    return render_template(
        'mini_statement.html',
        user=user,
        period_key=period_key,
        period_label=period_label,
        cutoff=cutoff,
        now=now,
        rows=rows,
        total_amount=sum(c.amount for c in rows),
    )


@app.route('/mark_announcements_read', methods=['POST'])
def mark_announcements_read():
    if 'user_id' not in session:
        return {'ok': False}, 401
    user = db.session.get(User, session['user_id'])
    if not user:
        return {'ok': False}, 401

    latest = Announcement.query.order_by(Announcement.id.desc()).first()
    if latest:
        user.last_seen_announcement_id = latest.id
        db.session.commit()
    return {'ok': True}


@app.route('/change_password', methods=['GET', 'POST'])
def change_password():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    if request.method == 'POST':
        current_password = request.form.get('current_password') or ''
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        if not check_password_hash(user.password, current_password):
            flash('Current password is incorrect.')
            return redirect(url_for('change_password'))

        if new_password != confirm_password:
            flash('New passwords do not match.')
            return redirect(url_for('change_password'))

        user.password = generate_password_hash(new_password, method='scrypt')
        db.session.commit()
        flash('Your password has been changed successfully!')

        if user.username == 'admin' and not is_impersonating():
            return redirect(url_for('admin'))
        return redirect(url_for('dashboard'))

    return render_template('change_password.html', user=user)


@app.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        identifier = (request.form.get('username') or '').strip()
        user = User.query.filter((User.username == identifier) | (User.email == identifier)).first()
        if user:
            code = str(random.randint(100000, 999999))
            user.reset_otp = code
            user.reset_otp_requested = True
            user.otp_expiry = utc_now() + timedelta(minutes=15)
            db.session.commit()

            try:
                send_email_message(
                    [user.email],
                    'Password Reset OTP - SACCO System',
                    f'Hello {user.username},\n\nYour password reset OTP is: {code}\n'
                    f'It is valid for 15 minutes.\n\nRegards,\nSACCO Administration',
                )
                flash(f'An OTP has been automatically sent to your email ({user.email}).')
            except Exception as e:
                flash(f'Failed to email OTP: {str(e)}.')

            return redirect(url_for('reset_password_otp'))
        flash('No account found with that username or email.')
    return render_template('forgot_password.html')


@app.route('/reset_password_otp', methods=['GET', 'POST'])
def reset_password_otp():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        otp = (request.form.get('otp') or '').strip()
        new_password = request.form.get('new_password') or ''
        user = User.query.filter_by(username=username).first()
        if user and user.reset_otp_requested and user.reset_otp == otp:
            if user.otp_expiry and utc_now() > user.otp_expiry:
                flash('OTP has expired. Please request a new one.')
                return redirect(url_for('forgot_password'))
            user.password = generate_password_hash(new_password, method='scrypt')
            user.reset_otp = None
            user.reset_otp_requested = False
            user.otp_expiry = None
            db.session.commit()
            flash('Password reset successfully. Please login.')
            return redirect(url_for('login'))
        flash('Invalid username or OTP code.')
    return render_template('reset_password_otp.html')


@app.route('/admin/generate_otp/<int:user_id>', methods=['POST'])
def admin_generate_otp(user_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    current_user = db.session.get(User, session['user_id'])

    if not current_user or current_user.username != 'admin':
        flash('Only Admin can generate password reset OTPs.')
        return redirect(url_for('admin'))

    target_user = User.query.get_or_404(user_id)

    code = str(random.randint(100000, 999999))
    target_user.reset_otp = code
    target_user.reset_otp_requested = True
    target_user.otp_expiry = utc_now() + timedelta(minutes=15)
    db.session.commit()

    try:
        send_email_message(
            [target_user.email],
            'Password Reset OTP - SACCO System',
            f'Hello {target_user.username},\n\nYour password reset OTP is: {code}\n'
            f'It is valid for 15 minutes.\n\nRegards,\nSACCO Administration',
        )
        flash(f'OTP successfully generated and emailed to {target_user.email}.')
    except Exception as e:
        flash(f'OTP generated for {target_user.username} (Email dispatch failed: {str(e)})')

    return redirect(url_for('admin'))


@app.route('/admin/delete_user/<int:user_id>', methods=['POST'])
def delete_user(user_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    current_user = db.session.get(User, session['user_id'])

    if not current_user or current_user.username != 'admin':
        flash('Only Admin can remove users from the system.')
        return redirect(url_for('admin'))

    target_user = User.query.get_or_404(user_id)

    if target_user.id == current_user.id:
        flash('You cannot remove your own active account.')
        return redirect(url_for('admin'))

    PaymentTransaction.query.filter_by(user_id=target_user.id).delete()
    Contribution.query.filter_by(user_id=target_user.id).delete()
    Loan.query.filter_by(user_id=target_user.id).delete()
    Feedback.query.filter_by(user_id=target_user.id).delete()

    db.session.delete(target_user)
    db.session.commit()
    flash(f'User {target_user.username} has been removed from the system.')
    return redirect(url_for('admin'))


@app.route('/admin/settings', methods=['POST'])
def update_settings():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    try:
        min_weekly = float(request.form.get('min_weekly_contribution'))
        if min_weekly < 0:
            raise ValueError()
    except (ValueError, TypeError):
        flash('Invalid minimum contribution amount.')
        return redirect(url_for('admin'))

    setting = Setting.query.filter_by(key='min_weekly_contribution').first()
    if not setting:
        setting = Setting(key='min_weekly_contribution', value=str(min_weekly))
        db.session.add(setting)
    else:
        setting.value = str(min_weekly)
    db.session.commit()
    flash('Minimum weekly contribution updated successfully.')
    return redirect(url_for('admin'))


@app.route('/admin/mpesa_till', methods=['POST'])
def update_mpesa_till():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    till_number = (request.form.get('mpesa_till_number') or '').strip()
    setting = Setting.query.filter_by(key='mpesa_till_number').first()
    if not setting:
        setting = Setting(key='mpesa_till_number', value=till_number)
        db.session.add(setting)
    else:
        setting.value = till_number
    db.session.commit()

    if till_number:
        flash(f'Active M-Pesa Till Number updated to {till_number}. STK Push is now active.')
    else:
        flash('M-Pesa Till Number cleared. STK Push is paused until a Till Number is set.')
    return redirect(url_for('admin'))


@app.route('/admin/mpesa_shortcode', methods=['POST'])
def update_mpesa_shortcode():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    shortcode = (request.form.get('mpesa_business_shortcode') or '').strip()
    setting = Setting.query.filter_by(key='mpesa_business_shortcode').first()
    if not setting:
        setting = Setting(key='mpesa_business_shortcode', value=shortcode)
        db.session.add(setting)
    else:
        setting.value = shortcode
    db.session.commit()

    if shortcode:
        flash(f'M-Pesa Store / Business Shortcode updated to {shortcode}.')
    else:
        flash('M-Pesa Store / Business Shortcode cleared (will default to Till Number).')
    return redirect(url_for('admin'))


@app.route('/admin/record_payment', methods=['POST'])
def admin_record_payment():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    try:
        member_id = int(request.form.get('user_id'))
        amount = float(request.form.get('amount'))
        if amount <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        flash('Please select a valid member and enter a positive amount.')
        return redirect(url_for('admin'))

    member = db.session.get(User, member_id)
    if not member:
        flash('Member account not found.')
        return redirect(url_for('admin'))

    account_type = (request.form.get('account_type') or '').strip()
    if account_type not in MANUAL_ACCOUNT_TYPES:
        flash('Invalid target account selected.')
        return redirect(url_for('admin'))

    payment_method = (request.form.get('payment_method') or 'Cash').strip()
    if payment_method not in ('Cash', 'Mpesa', 'Bank', 'Wallet'):
        payment_method = 'Cash'

    date_made = parse_optional_datetime(request.form.get('date_made'))
    if not date_made:
        flash('Invalid payment date format.')
        return redirect(url_for('admin'))

    if payment_method == 'Wallet' and (member.wallet_balance or 0.0) < amount:
        flash(f'{member.username} has insufficient Wallet balance ({member.wallet_balance or 0.0:.2f} KES).')
        return redirect(url_for('admin'))

    if payment_method == 'Wallet':
        member.wallet_balance = round((member.wallet_balance or 0.0) - amount, 2)

    contrib = Contribution(
        user_id=member.id,
        payment_method=payment_method,
        account_type=account_type,
        amount=round(amount, 2),
        status='Approved',
        date_made=date_made,
    )
    db.session.add(contrib)
    db.session.commit()

    if account_type == 'Wallet Top-up':
        member.wallet_balance = round((member.wallet_balance or 0.0) + round(amount, 2), 2)
        db.session.commit()

    update_user_balances(member.id)
    flash(
        f"Recorded {amount:.2f} KES ({payment_method}) into {member.username}'s "
        f"{account_type} account ({date_made.strftime('%Y-%m-%d %H:%M')})."
    )
    return redirect(url_for('admin'))


@app.route('/admin/add_fine', methods=['POST'])
def admin_add_fine():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    try:
        member_id = int(request.form.get('user_id'))
        amount = float(request.form.get('amount'))
        if amount <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        flash('Please select a valid member and enter a positive fine amount.')
        return redirect(url_for('admin'))

    member = db.session.get(User, member_id)
    if not member or member.username == 'admin':
        flash('Member account not found.')
        return redirect(url_for('admin'))

    reason = (request.form.get('reason') or 'manual').strip()[:60]
    date_made = parse_optional_datetime(request.form.get('date_made'))
    if not date_made:
        flash('Invalid fine date format.')
        return redirect(url_for('admin'))

    fine_amt = round(amount, 2)
    fine_row = Contribution(
        user_id=member.id,
        payment_method=f"manual-{reason}-{date_made.strftime('%Y%m%d%H%M%S')}",
        account_type='Defaulter Fine',
        amount=fine_amt,
        fine_amount=fine_amt,
        status='Pending',
        date_made=date_made,
    )
    db.session.add(fine_row)
    db.session.commit()

    flash(f'Added {fine_amt:.2f} KES defaulter fine to {member.username}.')
    return redirect(url_for('admin'))


@app.route('/admin/drop_fine/<int:contrib_id>', methods=['POST'])
def admin_drop_fine(contrib_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    contrib = Contribution.query.get_or_404(contrib_id)
    if contrib.account_type != 'Defaulter Fine' and not (contrib.fine_amount and contrib.fine_amount > 0):
        flash('Selected entry is not a defaulter fine.')
        return redirect(url_for('admin'))

    uid = contrib.user_id
    member = db.session.get(User, uid)
    member_name = member.username if member else f'User #{uid}'
    dropped_amount = _fine_value(contrib)

    db.session.delete(contrib)
    db.session.commit()
    update_user_balances(uid)

    flash(f'Dropped {dropped_amount:.2f} KES defaulter fine for {member_name}.')
    return redirect(url_for('admin'))


@app.route('/stk_status/<checkout_request_id>')
def stk_status(checkout_request_id):
    if 'user_id' not in session:
        return {'status': 'error', 'message': 'Unauthorized'}, 401

    tx = PaymentTransaction.query.filter_by(checkout_request_id=checkout_request_id).first()
    if not tx:
        return {'status': 'not_found', 'message': 'Transaction not found.'}, 404

    actor_id = session.get('admin_user_id') or session.get('user_id')
    if tx.user_id != session['user_id'] and tx.user_id != actor_id:
        return {'status': 'error', 'message': 'Forbidden'}, 403

    desc = (tx.result_desc or '').lower()
    if tx.status == 'Completed':
        return {
            'status': 'completed',
            'message': 'Payment completed successfully!',
            'receipt': tx.mpesa_receipt,
        }
    if tx.status == 'Cancelled' or 'cancel' in desc or 'request cancelled by user' in desc:
        return {
            'status': 'cancelled',
            'message': 'The payment was cancelled.',
        }
    if tx.status in ('Failed', 'TimedOut', 'Declined'):
        return {
            'status': 'failed',
            'message': 'Unable to complete the transaction.',
        }

    return {
        'status': 'pending',
        'message': 'Please check your phone to complete the payment.',
    }


@app.route('/mpesa/callback', methods=['POST'])
def mpesa_callback():
    data = request.get_json(silent=True) or {}
    stk_callback = data.get('Body', {}).get('stkCallback', {})
    checkout_id = stk_callback.get('CheckoutRequestID')
    result_code = stk_callback.get('ResultCode')
    result_desc = stk_callback.get('ResultDesc', '')

    receipt_number = None
    metadata_items = stk_callback.get('CallbackMetadata', {}).get('Item', [])
    for item in metadata_items:
        if item.get('Name') == 'MpesaReceiptNumber':
            receipt_number = item.get('Value')
            break

    if checkout_id:
        tx = PaymentTransaction.query.filter_by(checkout_request_id=checkout_id).first()
        if tx and tx.status == 'Pending':
            tx.result_desc = result_desc
            if receipt_number:
                tx.mpesa_receipt = str(receipt_number)

            try:
                contrib_ids = json.loads(tx.contribution_ids_json or '[]')
            except Exception:
                contrib_ids = []

            if str(result_code) == '0':
                tx.status = 'Completed'
                for cid in contrib_ids:
                    contrib = db.session.get(Contribution, cid)
                    if contrib and contrib.account_type == 'Defaulter Fine':
                        _settle_unpaid_fines_for_user(contrib.user_id, _fine_value(contrib))
                    _approve_single_contribution(contrib)
                db.session.commit()
                update_user_balances(tx.user_id)
            else:
                desc_lower = (result_desc or '').lower()
                if str(result_code) == '1032' or 'cancel' in desc_lower:
                    tx.status = 'Cancelled'
                else:
                    tx.status = 'Failed'
                for cid in contrib_ids:
                    contrib = db.session.get(Contribution, cid)
                    if contrib and contrib.status == 'Pending':
                        contrib.status = 'Declined'
                db.session.commit()

    return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200


@app.route('/admin/monthly_report')
def monthly_report():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    now_utc = utc_now()
    selected_month = request.args.get('month', now_utc.month, type=int)
    selected_year = request.args.get('year', now_utc.year, type=int)

    contributions = Contribution.query.options(db.joinedload(Contribution.user)).filter(
        extract('month', Contribution.date_made) == selected_month,
        extract('year', Contribution.date_made) == selected_year,
        Contribution.status == 'Approved',
    ).order_by(Contribution.date_made.desc()).all()

    totals = db.session.query(
        Contribution.account_type,
        func.sum(Contribution.amount),
    ).filter(
        extract('month', Contribution.date_made) == selected_month,
        extract('year', Contribution.date_made) == selected_year,
        Contribution.status == 'Approved',
    ).group_by(Contribution.account_type).all()

    totals_dict = {item[0]: item[1] for item in totals}
    grand_total = sum(
        val for k, val in totals_dict.items() if k != 'Defaulter Fine'
    )

    return render_template(
        'monthly_report.html',
        user=admin_user,
        contributions=contributions,
        totals_dict=totals_dict,
        grand_total=grand_total,
        selected_month=selected_month,
        selected_year=selected_year,
    )


@app.route('/admin/email_monthly_report/<int:year>/<int:month>', methods=['POST'])
def email_monthly_report(year, month):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access.')
        return redirect(url_for('dashboard'))

    contributions = Contribution.query.options(db.joinedload(Contribution.user)).filter(
        extract('month', Contribution.date_made) == month,
        extract('year', Contribution.date_made) == year,
        Contribution.status == 'Approved',
    ).all()

    totals = db.session.query(
        Contribution.account_type,
        func.sum(Contribution.amount),
    ).filter(
        extract('month', Contribution.date_made) == month,
        extract('year', Contribution.date_made) == year,
        Contribution.status == 'Approved',
    ).group_by(Contribution.account_type).all()

    totals_dict = {item[0]: item[1] for item in totals}
    grand_total = sum(
        val for k, val in totals_dict.items() if k != 'Defaulter Fine'
    )

    report_summary = f"""
Monthly General Report - {month}/{year}
=====================================

CATEGORY TOTALS:
- Weekly Contribution: {totals_dict.get('Weekly Contribution', 0.0):.2f} KES
- Personal Savings: {totals_dict.get('Personal Savings', 0.0):.2f} KES
- Loan Repayment: {totals_dict.get('Loan Repayment', 0.0):.2f} KES
- Collateral Damage: {totals_dict.get('Collateral Damage', 0.0):.2f} KES
-------------------------------------
GRAND TOTAL: {grand_total:.2f} KES

TRANSACTION DETAILS:
"""
    for c in contributions:
        if c.account_type != 'Defaulter Fine':
            report_summary += (
                f"- {c.date_made.strftime('%Y-%m-%d')} | {c.user.username} | "
                f"{c.account_type} | {c.amount:.2f} KES\n"
            )

    report_summary += '\nRegards,\nSACCO Administration'

    recipient_emails = [m.email for m in User.query.all() if m.email]

    try:
        sender_email, sender_password = get_mail_credentials()
        if not sender_password:
            raise RuntimeError('MAIL_PASSWORD environment variable is not configured.')

        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=20) as server:
            server.login(sender_email, sender_password)
            for email in recipient_emails:
                msg = MIMEText(
                    f'Please find below the monthly general report for {month}/{year}:\n{report_summary}'
                )
                msg['Subject'] = f'Monthly General Report ({month}/{year}) - SACCO System'
                msg['From'] = sender_email
                msg['To'] = email
                server.sendmail(sender_email, email, msg.as_string())

        flash(f'Monthly report for {month}/{year} successfully emailed to all members!')
    except Exception as e:
        flash(f'Failed to send report emails: {str(e)}')

    return redirect(url_for('monthly_report', month=month, year=year))


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        email = (request.form.get('email') or '').strip()
        phone_number = (request.form.get('phone_number') or '').strip()
        password = request.form.get('password') or ''
        role = request.form.get('role')
        package = request.form.get('contribution_package', 'weekly')

        if User.query.filter_by(username=username).first():
            flash('Username already exists.')
            return redirect(url_for('register'))
        if User.query.filter_by(email=email).first():
            flash('Email already exists.')
            return redirect(url_for('register'))

        try:
            hashed_pw = generate_password_hash(password, method='scrypt')
            assigned_role = role if role in ['HR MANAGER', 'ICT DIRECTOR', 'FINANCE CHAIRMAN'] else 'HR MANAGER'
            assigned_pkg = package if package in ('weekly', 'monthly') else 'weekly'

            user = User(
                username=username,
                email=email,
                phone_number=phone_number,
                password=hashed_pw,
                role=assigned_role,
                contribution_package=assigned_pkg,
            )
            db.session.add(user)
            db.session.commit()
            session['user_id'] = user.id
            flash('Registration successful.')
            return redirect(url_for('dashboard'))
        except Exception:
            db.session.rollback()
            flash('An error occurred during registration.')
            return redirect(url_for('register'))
    return render_template('register.html')


@app.route('/logout')
def logout():
    session.pop('admin_user_id', None)
    session.pop('user_id', None)
    flash('Logged out successfully.')
    return redirect(url_for('login'))


@app.route('/dashboard', methods=['GET', 'POST'])
def dashboard():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    impersonating = is_impersonating()
    if user.username == 'admin' and not impersonating:
        return redirect(url_for('admin'))

    if request.method == 'POST':
        content = request.form.get('content')
        if content:
            announcement = Announcement(content=content, publisher_id=user.id)
            db.session.add(announcement)
            db.session.commit()
            flash('Announcement broadcasted successfully.')
        return redirect(url_for('dashboard'))

    accrue_overdue_fines_for_user(user)
    pkg = user.contribution_package or 'weekly'
    late_status = is_contribution_late(pkg)
    current_fine = calculate_fine(pkg)
    cumulative_unpaid_fines = get_cumulative_unpaid_fines(user.id)
    effective_fine_due = max(cumulative_unpaid_fines, current_fine)
    min_amount = WEEKLY_RATE + effective_fine_due
    deadline_info = get_deadline_info(pkg)
    can_change_pkg, pkg_lock_until = can_change_package(user)
    if impersonating:
        can_change_pkg = True

    latest_announcement = Announcement.query.order_by(Announcement.id.desc()).first()
    last_seen_id = user.last_seen_announcement_id or 0
    unread_count = (
        Announcement.query.filter(Announcement.id > last_seen_id).count()
        if latest_announcement else 0
    )
    has_unread_announcements = unread_count > 0

    contributions = [
        c for c in Contribution.query.filter_by(user_id=user.id)
        .order_by(Contribution.date_made.desc()).all()
        if c.account_type != 'Defaulter Fine'
    ]
    loans = get_loans_for_user(user.id)
    feedbacks = Feedback.query.filter_by(
        user_id=user.id, deleted_by_member=False
    ).order_by(Feedback.date_submitted.desc()).all()
    announcements = Announcement.query.order_by(Announcement.date_posted.desc()).all()

    till_number = get_mpesa_till_number()

    return render_template(
        'dashboard.html',
        user=user,
        impersonating=impersonating,
        contributions=contributions,
        loans=loans,
        feedbacks=feedbacks,
        announcements=announcements,
        min_amount=min_amount,
        is_late_status=late_status or cumulative_unpaid_fines > 0,
        current_fine=current_fine,
        cumulative_unpaid_fines=cumulative_unpaid_fines,
        mpesa_till_number=till_number,
        stk_push_enabled=bool(till_number),
        deadline_info=deadline_info,
        can_change_pkg=can_change_pkg,
        pkg_lock_until=pkg_lock_until,
        unread_count=unread_count,
        has_unread_announcements=has_unread_announcements,
    )


@app.route('/update_profile_pic', methods=['POST'])
def update_profile_pic():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    file = request.files.get('profile_pic')
    if file and file.filename != '' and allowed_file(file.filename):
        upload_dir = os.path.join(app.root_path, UPLOAD_FOLDER)
        os.makedirs(upload_dir, exist_ok=True)

        filename = secure_filename(f'user_{user.id}_{file.filename}')
        file.save(os.path.join(upload_dir, filename))

        user.profile_pic = f'uploads/{filename}'
        db.session.commit()
        flash('Profile picture successfully updated!')
    else:
        flash('Please select a valid image file.')

    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))
    return redirect(url_for('dashboard'))


@app.route('/top_up_wallet', methods=['POST'])
def top_up_wallet():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))
    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))

    try:
        amount = float(request.form.get('amount'))
        if amount <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        msg = 'Invalid top-up amount.'
        if is_ajax_request():
            return {'ok': False, 'message': msg}, 400
        flash(msg)
        return redirect(url_for('dashboard'))

    phone = (request.form.get('mpesa_phone') or user.phone_number or '').strip()
    use_stk = is_stk_push_enabled() and (request.form.get('use_stk') == '1')

    contrib = Contribution(
        user_id=user.id,
        payment_method='Mpesa',
        account_type='Wallet Top-up',
        amount=amount,
        status='Pending',
    )
    db.session.add(contrib)
    db.session.commit()

    if use_stk:
        stk_ok, stk_msg, checkout_id = trigger_stk_push(
            phone_number=phone,
            amount=amount,
            user_id=user.id,
            purpose='wallet_topup',
            contribution_ids=[contrib.id],
            account_reference=f'WALLET-{user.id}',
            transaction_desc='Wallet Topup',
        )
        if is_ajax_request():
            return {
                'ok': bool(stk_ok and checkout_id),
                'checkout_request_id': checkout_id,
                'message': stk_msg,
            }
        flash(f'Wallet top-up request of {amount:.2f} KES recorded. {stk_msg}')
    else:
        flash(f'Wallet top-up request of {amount:.2f} KES submitted successfully. Waiting for admin approval.')
    return redirect(url_for('dashboard'))


@app.route('/contribute', methods=['POST'])
def contribute():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))
    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))

    payment_method = request.form.get('payment_method', 'Mpesa')
    account_type = request.form.get('account_type', 'Package Contribution')
    mpesa_phone = (request.form.get('mpesa_phone') or user.phone_number or '').strip()
    use_stk = is_stk_push_enabled() and (request.form.get('use_stk') == '1')

    try:
        amount = float(request.form.get('amount'))
        weeks_count = int(request.form.get('weeks_count', 1))
        if amount <= 0 or weeks_count < 1:
            raise ValueError()
    except (ValueError, TypeError):
        msg = 'Invalid contribution amount or weeks count.'
        if is_ajax_request() and payment_method == 'Mpesa' and use_stk:
            return {'ok': False, 'message': msg}, 400
        flash(msg)
        return redirect(url_for('dashboard'))

    if payment_method == 'Wallet' and (user.wallet_balance or 0.0) < amount:
        flash('Insufficient funds in your Wallet. Please top up first.')
        return redirect(url_for('dashboard'))

    if account_type in ('Package Contribution', 'Weekly Contribution'):
        split, created_ids, err = record_split_contribution(
            user=user,
            amount_paid=amount,
            weeks_count=weeks_count,
            payment_method=payment_method,
            status='Pending',
        )
        if err:
            if is_ajax_request() and payment_method == 'Mpesa' and use_stk:
                return {'ok': False, 'message': err}, 400
            flash(err)
            return redirect(url_for('dashboard'))

        if payment_method == 'Wallet':
            user.wallet_balance = round((user.wallet_balance or 0.0) - amount, 2)
            db.session.commit()

        stk_note = ''
        checkout_id = None
        stk_ok = False
        stk_msg = ''
        if payment_method == 'Mpesa' and use_stk:
            stk_ok, stk_msg, checkout_id = trigger_stk_push(
                phone_number=mpesa_phone,
                amount=amount,
                user_id=user.id,
                purpose='contribution',
                contribution_ids=created_ids,
                account_reference=f'SACCO-{user.id}',
                transaction_desc='SACCO Contrib',
            )
            stk_note = f' {stk_msg}'

        if is_ajax_request() and payment_method == 'Mpesa' and use_stk:
            return {
                'ok': bool(stk_ok and checkout_id),
                'checkout_request_id': checkout_id,
                'message': stk_msg,
            }

        msg = (
            f"Contribution split submitted: {split['weekly_amount']:.2f} KES Weekly, "
            f"{split['collateral_amount']:.2f} KES Collateral"
        )
        if split['fine_amount'] > 0:
            msg += f", {split['fine_amount']:.2f} KES Fine"
        if split['wallet_amount'] > 0:
            msg += f", {split['wallet_amount']:.2f} KES to Wallet"
        flash(msg + f' (Pending confirmation).{stk_note}')
        return redirect(url_for('dashboard'))

    if payment_method == 'Wallet':
        user.wallet_balance = round((user.wallet_balance or 0.0) - amount, 2)

    contrib = Contribution(
        user_id=user.id,
        payment_method=payment_method,
        account_type=account_type,
        amount=amount,
        status='Pending',
    )
    db.session.add(contrib)
    db.session.commit()

    stk_note = ''
    checkout_id = None
    stk_ok = False
    stk_msg = ''
    if payment_method == 'Mpesa' and use_stk:
        stk_ok, stk_msg, checkout_id = trigger_stk_push(
            phone_number=mpesa_phone,
            amount=amount,
            user_id=user.id,
            purpose='contribution',
            contribution_ids=[contrib.id],
            account_reference=f'SACCO-{user.id}',
            transaction_desc='SACCO Contrib',
        )
        stk_note = f' {stk_msg}'

    if is_ajax_request() and payment_method == 'Mpesa' and use_stk:
        return {
            'ok': bool(stk_ok and checkout_id),
            'checkout_request_id': checkout_id,
            'message': stk_msg,
        }

    flash(f'Contribution submitted successfully.{stk_note}')
    return redirect(url_for('dashboard'))


@app.route('/request_loan', methods=['POST'])
def request_loan():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))
    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))

    try:
        amount = float(request.form.get('amount'))
        reason = request.form.get('reason', '')
        if amount <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        flash('Invalid loan amount.')
        return redirect(url_for('dashboard'))

    new_loan = Loan(user_id=user.id, amount=amount, status='Pending')
    db.session.add(new_loan)
    db.session.commit()

    leaders = User.query.filter(
        (User.role.ilike('%finance%'))
        | (User.role.ilike('%admin%'))
        | (User.username == 'admin')
    ).all()

    recipient_emails = [l.email for l in leaders if l and l.email]
    if not recipient_emails:
        recipient_emails = ['chairman@sacco.com', 'finance@sacco.com']

    try:
        send_email_message(
            recipient_emails,
            f'New Loan Request - {user.username}',
            f'Hello,\n\nA new loan request of {amount:.2f} KES has been submitted by {user.username}.\n'
            f'Reason: {reason}\n\nPlease check the admin dashboard to review.',
        )
    except Exception as e:
        print(f'Email failed: {e}')

    flash('Loan request submitted successfully and notifications sent to leadership.')
    return redirect(url_for('dashboard'))


@app.route('/submit_feedback', methods=['POST'])
def submit_feedback():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))
    if user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))

    message = request.form.get('message')
    if message:
        db.session.add(Feedback(user_id=user.id, message=message))
        db.session.commit()
        flash('Feedback submitted successfully.')
    return redirect(url_for('dashboard'))


@app.route('/publish_announcement', methods=['POST'])
def publish_announcement():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    publisher_user = db.session.get(User, session['user_id'])
    if not publisher_user:
        return redirect(url_for('dashboard'))

    title = request.form.get('title')
    content = request.form.get('content')
    file = request.files.get('file')
    file_url = None
    if file and file.filename != '' and allowed_file(file.filename):
        upload_dir = os.path.join(app.root_path, UPLOAD_FOLDER)
        os.makedirs(upload_dir, exist_ok=True)
        filename = secure_filename(file.filename)
        file.save(os.path.join(upload_dir, filename))
        file_url = f'uploads/{filename}'
    db.session.add(
        Announcement(title=title, content=content, file_path=file_url, publisher_id=publisher_user.id)
    )
    db.session.commit()
    flash('Announcement broadcasted successfully across all accounts!')

    if publisher_user.username == 'admin' and not is_impersonating():
        return redirect(url_for('admin'))
    return redirect(url_for('dashboard'))


@app.route('/approve_contrib/<int:contrib_id>', methods=['POST'])
def approve_contrib(contrib_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    contrib = Contribution.query.get_or_404(contrib_id)

    if contrib.status == 'Approved':
        flash('Contribution is already approved.')
        return redirect(url_for('admin'))

    if contrib.account_type == 'Defaulter Fine':
        _settle_unpaid_fines_for_user(contrib.user_id, _fine_value(contrib))
    _approve_single_contribution(contrib)
    db.session.commit()
    update_user_balances(contrib.user_id)
    flash('Contribution approved successfully.')
    return redirect(url_for('admin'))


@app.route('/reject_contrib/<int:contrib_id>', methods=['POST'])
def reject_contrib(contrib_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    contrib = Contribution.query.get_or_404(contrib_id)
    if contrib.status != 'Declined':
        contrib.status = 'Declined'
        if contrib.payment_method == 'Wallet':
            user = db.session.get(User, contrib.user_id)
            if user:
                user.wallet_balance = round((user.wallet_balance or 0.0) + contrib.amount, 2)
        db.session.commit()
        update_user_balances(contrib.user_id)

    flash('Contribution declined.')
    return redirect(url_for('admin'))


@app.route('/delete_contrib/<int:contrib_id>', methods=['POST'])
def delete_contrib(contrib_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    contrib = Contribution.query.get_or_404(contrib_id)
    uid = contrib.user_id
    was_approved = contrib.status == 'Approved'

    if was_approved and contrib.account_type == 'Wallet Top-up':
        user = db.session.get(User, uid)
        if user:
            user.wallet_balance = round((user.wallet_balance or 0.0) - contrib.amount, 2)

    db.session.delete(contrib)
    db.session.commit()
    if was_approved:
        update_user_balances(uid)
    flash('Contribution deleted.')
    return redirect(url_for('admin'))


@app.route('/approve_loan/<int:loan_id>', methods=['POST'])
def approve_loan(loan_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    loan = Loan.query.get_or_404(loan_id)
    loan.status = 'Approved'
    db.session.commit()
    flash('Loan approved.')
    return redirect(url_for('admin'))


@app.route('/reject_loan/<int:loan_id>', methods=['POST'])
def reject_loan(loan_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    loan = Loan.query.get_or_404(loan_id)
    loan.status = 'Declined'
    db.session.commit()
    flash('Loan declined.')
    return redirect(url_for('admin'))


@app.route('/delete_loan/<int:loan_id>', methods=['POST'])
def delete_loan(loan_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    loan = Loan.query.get_or_404(loan_id)
    db.session.delete(loan)
    db.session.commit()
    flash('Loan request deleted successfully.')
    return redirect(url_for('admin'))


@app.route('/update_role/<int:user_id>', methods=['POST'])
def update_role(user_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])
    if not admin_user or admin_user.username != 'admin':
        return redirect(url_for('dashboard'))

    new_role = request.form.get('role')
    target_user = User.query.get_or_404(user_id)

    if target_user.username == 'admin':
        flash('Cannot modify the primary admin account role.', 'danger')
        return redirect(url_for('admin'))

    valid_roles = ['HR MANAGER', 'ICT DIRECTOR', 'FINANCE CHAIRMAN', 'System Admin', 'Member']
    if new_role in valid_roles:
        target_user.role = new_role
        db.session.commit()
        flash(f'Role updated successfully for {target_user.username}.')
    else:
        flash('Invalid role selected.')

    return redirect(url_for('admin'))


@app.route('/switch_role', methods=['POST'])
def switch_role():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    selected_role = request.form.get('role')
    if selected_role in LEADERSHIP_ROLES:
        user.role = selected_role
        db.session.commit()
        flash(f'Successfully switched view to {selected_role}.')
        return redirect(url_for('admin'))

    flash('Invalid role selected.')
    return redirect(url_for('dashboard'))


@app.route('/profile', methods=['GET', 'POST'])
def profile():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if not user:
        return redirect(url_for('login'))

    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        phone_number = (request.form.get('phone_number') or '').strip()

        existing_email = User.query.filter_by(email=email).first()
        if existing_email and existing_email.id != user.id:
            flash('Email already in use by another account.')
            return redirect(url_for('profile'))

        try:
            user.email = email
            user.phone_number = phone_number
            db.session.commit()
            flash('Profile updated successfully.')
        except Exception:
            db.session.rollback()
            flash('An error occurred while updating your profile.')

        return redirect(url_for('profile'))

    return render_template('profile.html', user=user)


@app.route('/admin')
def admin():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    admin_user = db.session.get(User, session['user_id'])

    if not admin_user or admin_user.username != 'admin':
        flash('Unauthorized access. Please log in with the admin account.')
        return redirect(url_for('dashboard'))

    members = User.query.all()
    for m in members:
        accrue_overdue_fines_for_user(m)

    all_contribs = Contribution.query.options(db.joinedload(Contribution.user)).order_by(Contribution.date_made.desc()).all()
    all_loans = get_all_admin_loans()
    feedbacks = Feedback.query.filter_by(deleted_by_admin=False).order_by(Feedback.date_submitted.desc()).all()
    announcements = Announcement.query.order_by(Announcement.date_posted.desc()).all()

    active_fines = [
        c for c in all_contribs
        if (c.account_type == 'Defaulter Fine' or (c.fine_amount and c.fine_amount > 0))
        and c.status != 'Approved'
    ]

    approved_contribs = [c for c in all_contribs if c.status == 'Approved']

    total_weekly = sum(c.amount for c in approved_contribs if c.account_type == 'Weekly Contribution')
    total_savings = sum(c.amount for c in approved_contribs if c.account_type == 'Personal Savings')
    total_collateral = sum(c.amount for c in approved_contribs if c.account_type == 'Collateral Damage')
    total_repayment = sum(c.amount for c in approved_contribs if c.account_type == 'Loan Repayment')
    total_unpaid_fines = round(sum(_fine_value(c) for c in active_fines), 2)

    wallet_transfers = [c for c in all_contribs if c.account_type == 'Wallet Top-up']
    total_wallet_topups = sum(c.amount for c in approved_contribs if c.account_type == 'Wallet Top-up')

    grand_total = total_weekly + total_savings + total_collateral + total_repayment

    current_min_weekly = get_min_weekly_amount()

    member_summaries = []
    for m in members:
        m_contribs = [c for c in approved_contribs if c.user_id == m.id]
        w_bal = sum(c.amount for c in m_contribs if c.account_type == 'Weekly Contribution')
        s_bal = sum(c.amount for c in m_contribs if c.account_type == 'Personal Savings')
        c_bal = sum(c.amount for c in m_contribs if c.account_type == 'Collateral Damage')
        r_bal = sum(c.amount for c in m_contribs if c.account_type == 'Loan Repayment')
        tot_bal = w_bal + s_bal + c_bal + r_bal
        m_unpaid_fines = round(
            sum(_fine_value(c) for c in active_fines if c.user_id == m.id), 2
        )

        member_summaries.append({
            'user': m,
            'username': m.username,
            'email': m.email,
            'weekly_balance': w_bal,
            'weekly_total': w_bal,
            'savings_balance': s_bal,
            'savings_total': s_bal,
            'collateral_balance': c_bal,
            'collateral_total': c_bal,
            'loan_repayment_balance': r_bal,
            'loan_repayment_total': r_bal,
            'unpaid_fines': m_unpaid_fines,
            'total_balance': tot_bal,
            'grand_total': tot_bal,
            'account_status': 'Active',
        })

    return render_template(
        'admin.html',
        user=admin_user,
        admin_user=admin_user,
        all_contribs=all_contribs,
        active_fines=active_fines,
        all_loans=all_loans,
        feedbacks=feedbacks,
        members=members,
        announcements=announcements,
        total_weekly=total_weekly,
        total_savings=total_savings,
        total_collateral=total_collateral,
        total_repayment=total_repayment,
        total_fines=total_unpaid_fines,
        total_unpaid_fines=total_unpaid_fines,
        wallet_transfers=wallet_transfers,
        total_wallet_topups=total_wallet_topups,
        grand_total=grand_total,
        current_min_weekly=current_min_weekly,
        member_summaries=member_summaries,
        mpesa_till_number=get_mpesa_till_number(),
        mpesa_business_shortcode=get_mpesa_shortcode(),
    )


if __name__ == '__main__':
    app.run(debug=os.environ.get('FLASK_DEBUG', 'false').lower() == 'true')