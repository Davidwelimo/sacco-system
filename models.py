from datetime import datetime
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class User(db.Model):
    __tablename__ = 'user'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    phone_number = db.Column(db.String(20), nullable=True)
    password = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(50), default='Member')
    contribution_package = db.Column(db.String(20), default='weekly', nullable=False)
    package_locked_until = db.Column(db.DateTime, nullable=True)
    last_seen_announcement_id = db.Column(db.Integer, default=0, nullable=False)

    weekly_balance = db.Column(db.Float, default=0.0)
    savings_balance = db.Column(db.Float, default=0.0)
    loan_repayment_balance = db.Column(db.Float, default=0.0)
    collateral_balance = db.Column(db.Float, default=0.0)
    wallet_balance = db.Column(db.Float, default=0.0)

    reset_otp = db.Column(db.String(10), nullable=True)
    reset_otp_requested = db.Column(db.Boolean, default=False)
    otp_expiry = db.Column(db.DateTime, nullable=True)
    profile_pic = db.Column(db.String(255), nullable=True, default='uploads/default_avatar.png')

    contributions = db.relationship('Contribution', backref='user', lazy=True)
    loans = db.relationship('Loan', backref='user', lazy=True)
    feedbacks = db.relationship('Feedback', backref='user', lazy=True)
    payment_transactions = db.relationship('PaymentTransaction', backref='user', lazy=True)


class Contribution(db.Model):
    __tablename__ = 'contribution'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    payment_method = db.Column(db.String(50), default='Mpesa')
    account_type = db.Column(db.String(50), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    fine_amount = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='Pending')
    date_made = db.Column(db.DateTime, default=datetime.utcnow)


class Loan(db.Model):
    __tablename__ = 'loan'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='Pending')
    date_submitted = db.Column(db.DateTime, default=datetime.utcnow)


class Feedback(db.Model):
    __tablename__ = 'feedback'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    message = db.Column(db.Text, nullable=False)
    date_submitted = db.Column(db.DateTime, default=datetime.utcnow)
    deleted_by_member = db.Column(db.Boolean, default=False)
    deleted_by_admin = db.Column(db.Boolean, default=False)


class Announcement(db.Model):
    __tablename__ = 'announcement'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(150), nullable=False)
    content = db.Column(db.Text, nullable=False)
    file_path = db.Column(db.String(200), nullable=True)
    publisher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    date_posted = db.Column(db.DateTime, default=datetime.utcnow)


class Setting(db.Model):
    __tablename__ = 'setting'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.String(255), nullable=False)


class PaymentTransaction(db.Model):
    __tablename__ = 'payment_transaction'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    purpose = db.Column(db.String(30), default='contribution', nullable=False)
    contribution_ids_json = db.Column(db.Text, nullable=True)
    amount = db.Column(db.Float, nullable=False)
    phone_number = db.Column(db.String(20), nullable=True)
    checkout_request_id = db.Column(db.String(100), unique=True, nullable=True, index=True)
    merchant_request_id = db.Column(db.String(100), nullable=True)
    mpesa_receipt = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(20), default='Pending', nullable=False)
    result_desc = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)