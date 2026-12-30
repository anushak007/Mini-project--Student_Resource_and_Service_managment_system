import os
import re
import random
import hashlib
import hmac
import json
import uuid
import unicodedata
import base64
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

import mysql.connector
from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, abort
)
from flask_mail import Mail, Message
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "change-this-secret-before-deployment")
app.config.update(
    MAIL_SERVER=os.getenv("MAIL_SERVER", "smtp.gmail.com"),
    MAIL_PORT=int(os.getenv("MAIL_PORT", "587")),
    MAIL_USE_TLS=True,
    MAIL_USERNAME=os.getenv("MAIL_USERNAME"),
    MAIL_PASSWORD=os.getenv("MAIL_PASSWORD"),
    MAIL_DEFAULT_SENDER=os.getenv("MAIL_USERNAME"),
    RAZORPAY_KEY_ID=os.getenv("RAZORPAY_KEY_ID", "").strip(),
    RAZORPAY_KEY_SECRET=os.getenv("RAZORPAY_KEY_SECRET", "").strip(),
    RAZORPAY_WEBHOOK_SECRET=os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip(),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    UPLOAD_FOLDER=str(Path(app.root_path) / "static" / "uploads" / "lost_found"),
)
mail = Mail(app)


def razorpay_enabled():
    return bool(app.config.get("RAZORPAY_KEY_ID") and app.config.get("RAZORPAY_KEY_SECRET"))


def razorpay_api_request(method, endpoint, payload=None):
    """Call Razorpay from the server; never expose the API secret to the browser."""
    key_id = app.config.get("RAZORPAY_KEY_ID")
    key_secret = app.config.get("RAZORPAY_KEY_SECRET")
    if not key_id or not key_secret:
        raise RuntimeError("Razorpay API keys are not configured.")
    auth = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("ascii")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        "https://api.razorpay.com/v1/" + endpoint.lstrip("/"),
        data=body,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        app.logger.warning("Razorpay request failed (%s): %s", method, getattr(exc, "code", type(exc).__name__))
        raise RuntimeError("The payment provider could not complete the request.") from exc


def create_razorpay_order(order):
    total = Decimal(str(order["total"])).quantize(Decimal("0.01"))
    if total < Decimal("1.00"):
        raise ValueError("Online payments must be at least ₹1.00.")
    receipt = f"{order['order_code'][:25]}_{uuid.uuid4().hex[:8]}"
    gateway_order = razorpay_api_request("POST", "orders", {
        "amount": int(total * 100),
        "currency": "INR",
        "receipt": receipt,
        "notes": {"campus_order_id": str(order["id"])},
    })
    gateway_id = gateway_order.get("id")
    if not gateway_id or gateway_order.get("amount") != int(total * 100) or gateway_order.get("currency") != "INR":
        raise RuntimeError("The payment provider returned an invalid order.")
    con = db(); cur = con.cursor()
    cur.execute("""UPDATE canteen_orders SET gateway_order_id=%s,gateway_payment_id=NULL,
        payment_status='pending' WHERE id=%s AND user_id=%s AND payment_method='razorpay' AND status!='cancelled'""",
        (gateway_id, order["id"], order["user_id"]))
    updated = cur.rowcount
    con.commit(); cur.close(); con.close()
    if not updated:
        raise RuntimeError("This canteen order can no longer be paid.")
    return gateway_id

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
ITEM_CATEGORIES = [
    "Electronics", "ID Cards & Wallets", "Bags", "Books & Notes",
    "Clothing & Accessories", "Keys", "Sports Items", "Other"
]
CRT_FOUND_ITEM_POINTS = 30
CRT_LEVELS = [
    {"name": "Beginner", "threshold": 0, "next": 100},
    {"name": "Bronze Contributor", "threshold": 100, "next": 250},
    {"name": "Silver Contributor", "threshold": 250, "next": 500},
    {"name": "Gold Contributor", "threshold": 500, "next": 1000},
    {"name": "Platinum Contributor", "threshold": 1000, "next": None},
]
CRT_CERTIFICATE_LEVELS = [
    {"name": "Bronze Contributor", "threshold": 100},
    {"name": "Silver Contributor", "threshold": 250},
    {"name": "Gold Contributor", "threshold": 500},
    {"name": "Platinum Contributor", "threshold": 1000},
]
CANTEEN_OPERATOR_ROLES = ("canteen", "staff", "admin")


def report_fingerprint(item_type, item_name, category, location, event_date):
    """Fingerprint repeated reports with the same item, category, place and date."""
    values = [item_type, item_name, category, location, event_date]
    normalized = []
    for value in values:
        text = unicodedata.normalize("NFKC", str(value or "")).casefold()
        text = " ".join(text.split())
        normalized.append(text)
    payload = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def crt_level_for(points):
    current = CRT_LEVELS[0]
    for level in CRT_LEVELS:
        if points >= level["threshold"]:
            current = level
    return current


def ensure_crt_account(cur, user_id):
    cur.execute("INSERT IGNORE INTO crt_accounts (user_id) VALUES (%s)", (user_id,))


def db():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "campus_connect"),
    )


def init_db():
    con = db()
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INT AUTO_INCREMENT PRIMARY KEY,
            full_name VARCHAR(100) NOT NULL,
            usn VARCHAR(30) NOT NULL UNIQUE,
            college_email VARCHAR(150) NOT NULL UNIQUE,
            department VARCHAR(80) NOT NULL,
            year_of_study VARCHAR(20) NOT NULL,
            semester VARCHAR(20) NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            role ENUM('student','staff','admin','canteen') NOT NULL DEFAULT 'student',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("ALTER TABLE users MODIFY role ENUM('student','staff','admin','canteen') NOT NULL DEFAULT 'student'")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS email_otps (
            id INT AUTO_INCREMENT PRIMARY KEY,
            usn VARCHAR(30) NOT NULL,
            email VARCHAR(150) NOT NULL,
            purpose VARCHAR(20) NOT NULL,
            otp_hash VARCHAR(64) NOT NULL,
            expires_at DATETIME NOT NULL,
            verified TINYINT(1) NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX (usn, purpose)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lost_found_items (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            item_type ENUM('lost','found') NOT NULL,
            item_name VARCHAR(120) NOT NULL,
            category VARCHAR(60) NOT NULL,
            description TEXT NOT NULL,
            location VARCHAR(180) NOT NULL,
            event_date DATE NOT NULL,
            image_filename VARCHAR(255) NULL,
            verification_question VARCHAR(255) NULL,
            verification_answer_hash VARCHAR(255) NULL,
            status ENUM('open','claimed','returned','closed') NOT NULL DEFAULT 'open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_items_type_status (item_type, status),
            INDEX idx_items_created (created_at),
            CONSTRAINT fk_lf_item_user FOREIGN KEY (user_id) REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lost_found_claims (
            id INT AUTO_INCREMENT PRIMARY KEY,
            item_id INT NOT NULL,
            claimant_id INT NOT NULL,
            message TEXT NOT NULL,
            status ENUM('pending','approved','rejected') NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_item_claimant (item_id, claimant_id),
            INDEX idx_claimant_status (claimant_id, status),
            CONSTRAINT fk_lf_claim_item FOREIGN KEY (item_id) REFERENCES lost_found_items(id)
                ON DELETE CASCADE,
            CONSTRAINT fk_lf_claim_user FOREIGN KEY (claimant_id) REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lost_found_notifications (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            message VARCHAR(255) NOT NULL,
            link_url VARCHAR(255) NOT NULL,
            is_read TINYINT(1) NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_notifications_user (user_id, is_read, created_at),
            CONSTRAINT fk_lf_notification_user FOREIGN KEY (user_id) REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)
    # CRT account balances are a cached total; the transaction ledger remains the source of truth.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crt_accounts (
            user_id INT PRIMARY KEY,
            balance INT NOT NULL DEFAULT 0,
            lifetime_earned INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            CONSTRAINT fk_crt_account_user FOREIGN KEY (user_id) REFERENCES users(id)
                ON DELETE CASCADE,
            CHECK (balance >= 0),
            CHECK (lifetime_earned >= 0)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crt_transactions (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            item_id INT NULL,
            transaction_type VARCHAR(40) NOT NULL,
            points INT NOT NULL,
            description VARCHAR(255) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_crt_item_award (item_id, transaction_type),
            INDEX idx_crt_user_date (user_id, created_at),
            CONSTRAINT fk_crt_transaction_user FOREIGN KEY (user_id) REFERENCES users(id)
                ON DELETE CASCADE,
            CONSTRAINT fk_crt_transaction_item FOREIGN KEY (item_id) REFERENCES lost_found_items(id)
                ON DELETE RESTRICT,
            CHECK (points > 0)
        )
    """)
    # Student project listings and join requests for Find Teammates.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS teammate_projects (
            id INT AUTO_INCREMENT PRIMARY KEY,
            owner_id INT NOT NULL,
            title VARCHAR(120) NOT NULL,
            description TEXT NOT NULL,
            skills VARCHAR(255) NOT NULL,
            department VARCHAR(80) NOT NULL,
            year_of_study VARCHAR(20) NOT NULL,
            team_size INT NOT NULL DEFAULT 4,
            status ENUM('open','closed') NOT NULL DEFAULT 'open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_team_project_open (status, created_at),
            CONSTRAINT fk_team_project_owner FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS teammate_applications (
            id INT AUTO_INCREMENT PRIMARY KEY,
            project_id INT NOT NULL,
            applicant_id INT NOT NULL,
            message VARCHAR(600) NOT NULL,
            status ENUM('pending','accepted','declined') NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_teammate_application (project_id, applicant_id),
            INDEX idx_teammate_applicant (applicant_id, created_at),
            CONSTRAINT fk_teammate_application_project FOREIGN KEY (project_id) REFERENCES teammate_projects(id) ON DELETE CASCADE,
            CONSTRAINT fk_teammate_application_user FOREIGN KEY (applicant_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    # Chef accounts are separate from student and college staff accounts.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS canteen_staff (
            id INT AUTO_INCREMENT PRIMARY KEY,
            chef_id VARCHAR(40) NOT NULL UNIQUE,
            full_name VARCHAR(100) NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Canteen staff manage the menu; students place pickup orders.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS canteen_menu_items (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            description VARCHAR(255) NOT NULL DEFAULT '',
            category VARCHAR(50) NOT NULL,
            price DECIMAL(10,2) NOT NULL,
            is_available TINYINT(1) NOT NULL DEFAULT 1,
            created_by INT NULL,
            created_by_chef_id INT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_canteen_menu (is_available, category),
            CONSTRAINT fk_canteen_menu_user FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE RESTRICT,
            CONSTRAINT fk_canteen_menu_chef FOREIGN KEY (created_by_chef_id) REFERENCES canteen_staff(id) ON DELETE SET NULL,
            CHECK (price >= 0)
        )
    """)
    # Migrate older menu tables without deleting existing items or creators.
    cur.execute("ALTER TABLE canteen_menu_items MODIFY created_by INT NULL")
    cur.execute("SHOW COLUMNS FROM canteen_menu_items LIKE 'created_by_chef_id'")
    if not cur.fetchone():
        cur.execute("ALTER TABLE canteen_menu_items ADD COLUMN created_by_chef_id INT NULL AFTER created_by")
    cur.execute("""SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='canteen_menu_items'
        AND CONSTRAINT_NAME='fk_canteen_menu_chef'""")
    if cur.fetchone()[0] == 0:
        cur.execute("""ALTER TABLE canteen_menu_items ADD CONSTRAINT fk_canteen_menu_chef
            FOREIGN KEY (created_by_chef_id) REFERENCES canteen_staff(id) ON DELETE SET NULL""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS canteen_orders (
            id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            order_code VARCHAR(20) NOT NULL UNIQUE,
            total DECIMAL(10,2) NOT NULL,
            payment_method ENUM('cash','upi_at_counter','razorpay') NOT NULL,
            payment_status ENUM('pending','paid','failed') NOT NULL DEFAULT 'pending',
            gateway_order_id VARCHAR(64) NULL,
            gateway_payment_id VARCHAR(64) NULL,
            status ENUM('placed','preparing','ready','completed','cancelled') NOT NULL DEFAULT 'placed',
            pickup_note VARCHAR(255) NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_canteen_order_user (user_id, created_at),
            INDEX idx_canteen_order_status (status, created_at),
            UNIQUE KEY uq_canteen_gateway_order (gateway_order_id),
            UNIQUE KEY uq_canteen_gateway_payment (gateway_payment_id),
            CONSTRAINT fk_canteen_order_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            CHECK (total >= 0)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS canteen_order_items (
            id INT AUTO_INCREMENT PRIMARY KEY,
            order_id INT NOT NULL,
            menu_item_id INT NULL,
            item_name VARCHAR(100) NOT NULL,
            unit_price DECIMAL(10,2) NOT NULL,
            quantity INT NOT NULL,
            line_total DECIMAL(10,2) NOT NULL,
            CONSTRAINT fk_canteen_order_item_order FOREIGN KEY (order_id) REFERENCES canteen_orders(id) ON DELETE CASCADE,
            CONSTRAINT fk_canteen_order_item_menu FOREIGN KEY (menu_item_id) REFERENCES canteen_menu_items(id) ON DELETE SET NULL,
            CHECK (quantity > 0),
            CHECK (unit_price >= 0),
            CHECK (line_total >= 0)
        )
    """)
    # Additive migration for databases that already have canteen orders.
    cur.execute("ALTER TABLE canteen_orders MODIFY payment_method ENUM('cash','upi_at_counter','razorpay') NOT NULL")
    for column, definition in (("gateway_order_id", "VARCHAR(64) NULL"), ("gateway_payment_id", "VARCHAR(64) NULL")):
        try:
            cur.execute(f"ALTER TABLE canteen_orders ADD COLUMN {column} {definition}")
        except mysql.connector.Error as exc:
            if exc.errno != 1060:
                raise
    for index_name, column in (("uq_canteen_gateway_order", "gateway_order_id"), ("uq_canteen_gateway_payment", "gateway_payment_id")):
        try:
            cur.execute(f"CREATE UNIQUE INDEX {index_name} ON canteen_orders ({column})")
        except mysql.connector.Error as exc:
            if exc.errno != 1061:
                raise
    # Safe in-place migration for databases created before CRT was added.
    try:
        cur.execute("ALTER TABLE lost_found_items ADD COLUMN report_fingerprint CHAR(64) NULL")
    except mysql.connector.Error as exc:
        if exc.errno != 1060:  # Duplicate column name
            raise
    try:
        cur.execute("CREATE UNIQUE INDEX uq_lf_report_fingerprint ON lost_found_items (report_fingerprint)")
    except mysql.connector.Error as exc:
        if exc.errno != 1061:  # Duplicate key name
            raise
    con.commit()
    cur.close()
    con.close()
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)


def otp_digest(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def send_otp(email, usn, purpose):
    code = f"{random.randint(0, 999999):06d}"
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO email_otps (usn,email,purpose,otp_hash,expires_at) VALUES (%s,%s,%s,%s,%s)",
        (usn, email, purpose, otp_digest(code), datetime.now() + timedelta(minutes=10))
    )
    con.commit()
    cur.close()
    con.close()

    if not app.config.get("MAIL_USERNAME") or not app.config.get("MAIL_PASSWORD"):
        app.logger.warning("SMTP is not configured. Development OTP for %s: %s", email, code)
        return False

    msg = Message(
        subject="Campus Connect verification code",
        recipients=[email],
        body=f"Your Campus Connect verification code is {code}. It expires in 10 minutes. If you did not request this, ignore this email."
    )
    mail.send(msg)
    return True


def check_otp(usn, email, purpose, code):
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT id, otp_hash, expires_at FROM email_otps
        WHERE usn=%s AND email=%s AND purpose=%s AND verified=0
        ORDER BY id DESC LIMIT 1
    """, (usn, email, purpose))
    row = cur.fetchone()
    if not row or row["expires_at"] < datetime.now() or row["otp_hash"] != otp_digest(code):
        cur.close()
        con.close()
        return False
    cur.execute("UPDATE email_otps SET verified=1 WHERE id=%s", (row["id"],))
    con.commit()
    cur.close()
    con.close()
    return True


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped


def allowed_image(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS


def save_item_image(file_storage):
    if not file_storage or not file_storage.filename:
        return None
    original = secure_filename(file_storage.filename)
    if not original or not allowed_image(original):
        raise ValueError("Please upload a PNG, JPG, JPEG or WEBP image.")
    extension = original.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{extension}"
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    file_storage.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))
    return filename


def notify_user(user_id, message, endpoint, **values):
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO lost_found_notifications (user_id, message, link_url) VALUES (%s,%s,%s)",
        (user_id, message, url_for(endpoint, **values))
    )
    con.commit()
    cur.close()
    con.close()


def get_item(item_id):
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT i.*, u.full_name AS reporter_name, u.usn AS reporter_usn,
               u.college_email AS reporter_email
        FROM lost_found_items i
        JOIN users u ON u.id = i.user_id
        WHERE i.id = %s
    """, (item_id,))
    item = cur.fetchone()
    cur.close()
    con.close()
    return item


@app.route("/")
def home():
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        usn = request.form.get("usn", "").strip().upper()
        password = request.form.get("password", "")
        con = db()
        cur = con.cursor(dictionary=True)
        cur.execute("SELECT * FROM users WHERE usn=%s", (usn,))
        user = cur.fetchone()
        cur.close()
        con.close()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["usn"] = user["usn"]
            session["name"] = user["full_name"]
            session["role"] = user["role"]
            return redirect(url_for("dashboard"))
        flash("Incorrect USN or password. Please try again.", "error")
    return render_template("login.html")


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        data = {
            k: request.form.get(k, "").strip()
            for k in [
                "full_name", "usn", "college_email",
                "department", "year_of_study", "semester"
            ]
        }
        data["usn"] = data["usn"].upper()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        if not all(data.values()) or not password:
            flash("Please complete all fields.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif len(password) < 8:
            flash("Use a password with at least 8 characters.", "error")
        else:
            con = db()
            cur = con.cursor()
            try:
                cur.execute(
                    "SELECT id FROM users WHERE usn=%s OR college_email=%s",
                    (data["usn"], data["college_email"])
                )
                exists = cur.fetchone()
                if exists:
                    flash("That USN or college email is already registered.", "error")
                else:
                    cur.execute("""
                        INSERT INTO users (
                            full_name, usn, college_email, department,
                            year_of_study, semester, password_hash
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """, (
                        data["full_name"], data["usn"], data["college_email"],
                        data["department"], data["year_of_study"], data["semester"],
                        generate_password_hash(password)
                    ))
                    con.commit()
                    flash("Account created successfully! Please log in.", "success")
                    return redirect(url_for("login"))
            except mysql.connector.Error:
                con.rollback()
                app.logger.exception("Signup failed")
                flash("Unable to create account. Please try again.", "error")
            finally:
                cur.close()
                con.close()
    return render_template("signup.html")


@app.route("/verify-signup", methods=["GET", "POST"])
def verify_signup():
    pending = session.get("pending_signup")
    if not pending:
        return redirect(url_for("signup"))
    if request.method == "POST":
        code = request.form.get("otp", "").strip()
        if check_otp(pending["usn"], pending["college_email"], "signup", code):
            con = db()
            cur = con.cursor()
            try:
                cur.execute("""
                    INSERT INTO users (full_name,usn,college_email,department,year_of_study,semester,password_hash)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                """, (
                    pending["full_name"], pending["usn"], pending["college_email"],
                    pending["department"], pending["year_of_study"], pending["semester"],
                    pending["password_hash"]
                ))
                con.commit()
                session.pop("pending_signup", None)
                flash("Your account is ready. Please log in.", "success")
                return redirect(url_for("login"))
            except mysql.connector.IntegrityError:
                con.rollback()
                flash("This USN or email is already registered.", "error")
            finally:
                cur.close()
                con.close()
        else:
            flash("Invalid or expired verification code.", "error")
    return render_template(
        "verify_otp.html", heading="Verify your college email",
        description=f"Enter the 6-digit code sent to {pending['college_email']}"
    )


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        usn = request.form.get("usn", "").strip().upper()
        email = request.form.get("college_email", "").strip()
        con = db()
        cur = con.cursor()
        cur.execute("SELECT id FROM users WHERE usn=%s AND college_email=%s", (usn, email))
        found = cur.fetchone()
        cur.close()
        con.close()
        if found:
            session["password_reset"] = {"usn": usn, "email": email}
            try:
                sent = send_otp(email, usn, "reset")
                flash(
                    "Verification code sent." if sent else "Configure SMTP settings to send the verification email.",
                    "success" if sent else "error"
                )
                if sent:
                    return redirect(url_for("verify_reset"))
            except Exception:
                app.logger.exception("Could not send reset OTP")
                flash("Unable to send verification email. Check SMTP settings.", "error")
        else:
            flash("We could not verify those account details. Check your USN and registered email.", "error")
    return render_template("forgot_password.html")


@app.route("/verify-reset", methods=["GET", "POST"])
def verify_reset():
    reset = session.get("password_reset")
    if not reset:
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        if check_otp(reset["usn"], reset["email"], "reset", request.form.get("otp", "").strip()):
            session["reset_verified"] = True
            return redirect(url_for("reset_password"))
        flash("Invalid or expired verification code.", "error")
    return render_template(
        "verify_otp.html", heading="Verify your identity",
        description=f"Enter the 6-digit code sent to {reset['email']}"
    )


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    reset = session.get("password_reset")
    if not reset or not session.get("reset_verified"):
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        else:
            con = db()
            cur = con.cursor()
            cur.execute(
                "UPDATE users SET password_hash=%s WHERE usn=%s AND college_email=%s",
                (generate_password_hash(password), reset["usn"], reset["email"])
            )
            con.commit()
            cur.close()
            con.close()
            session.pop("password_reset", None)
            session.pop("reset_verified", None)
            flash("Password updated. You can now log in.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html")


@app.route("/dashboard")
@login_required
def dashboard():
    con = db()
    cur = con.cursor(dictionary=True)
    ensure_crt_account(cur, session["user_id"])
    con.commit()
    cur.execute("SELECT balance, lifetime_earned FROM crt_accounts WHERE user_id=%s", (session["user_id"],))
    crt_summary = cur.fetchone() or {"balance": 0, "lifetime_earned": 0}
    cur.close()
    con.close()
    crt_summary["level"] = crt_level_for(crt_summary["lifetime_earned"])["name"]
    return render_template(
        "dashboard.html", name=session.get("name"), role=session.get("role"),
        crt_summary=crt_summary
    )


# --------------------------- LOST & FOUND MODULE ---------------------------

@app.route("/lost-found")
@login_required
def lost_found_dashboard():
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT
            SUM(item_type='lost' AND status='open') AS open_lost,
            SUM(item_type='found' AND status='open') AS open_found,
            SUM(status='returned') AS returned_count
        FROM lost_found_items
    """)
    stats = cur.fetchone() or {}
    cur.execute("""
        SELECT i.*, u.full_name AS reporter_name
        FROM lost_found_items i
        JOIN users u ON u.id=i.user_id
        WHERE i.status IN ('open','claimed')
        ORDER BY i.created_at DESC LIMIT 6
    """)
    recent_items = cur.fetchall()
    cur.execute("""
        SELECT COUNT(*) AS unread FROM lost_found_notifications
        WHERE user_id=%s AND is_read=0
    """, (session["user_id"],))
    unread = cur.fetchone()["unread"]
    cur.close()
    con.close()
    return render_template(
        "lost_found/overview.html", stats=stats, recent_items=recent_items,
        unread=unread, categories=ITEM_CATEGORIES
    )


def item_listing(item_type):
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    location = request.args.get("location", "").strip()
    conditions = ["i.item_type=%s", "i.status IN ('open','claimed')"]
    params = [item_type]
    if search:
        conditions.append("(i.item_name LIKE %s OR i.description LIKE %s)")
        params.extend([f"%{search}%", f"%{search}%"])
    if category in ITEM_CATEGORIES:
        conditions.append("i.category=%s")
        params.append(category)
    if location:
        conditions.append("i.location LIKE %s")
        params.append(f"%{location}%")

    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute(f"""
        SELECT i.*, u.full_name AS reporter_name
        FROM lost_found_items i
        JOIN users u ON u.id=i.user_id
        WHERE {' AND '.join(conditions)}
        ORDER BY i.created_at DESC
    """, tuple(params))
    items = cur.fetchall()
    cur.close()
    con.close()
    return render_template(
        "lost_found/listing.html", items=items, item_type=item_type,
        search=search, selected_category=category, location=location,
        categories=ITEM_CATEGORIES
    )


@app.route("/lost-found/lost")
@login_required
def lost_items():
    return item_listing("lost")


@app.route("/lost-found/found")
@login_required
def found_items():
    return item_listing("found")


@app.route("/lost-found/report", methods=["GET", "POST"])
@login_required
def report_item():
    if request.method == "POST":
        item_type = request.form.get("item_type", "").strip()
        item_name = request.form.get("item_name", "").strip()
        category = request.form.get("category", "").strip()
        description = request.form.get("description", "").strip()
        location = request.form.get("location", "").strip()
        event_date = request.form.get("event_date", "").strip()
        verification_question = request.form.get("verification_question", "").strip()
        verification_answer = request.form.get("verification_answer", "").strip()
        image = request.files.get("image")

        if item_type not in ("lost", "found") or not all(
            [item_name, category, description, location, event_date]
        ):
            flash("Please complete all required item details.", "error")
        elif category not in ITEM_CATEGORIES:
            flash("Please choose a valid category.", "error")
        elif item_type == "found" and (not verification_question or not verification_answer):
            flash("Found-item reports need a private ownership question and answer.", "error")
        else:
            try:
                image_filename = save_item_image(image)
                answer_hash = (
                    generate_password_hash(verification_answer.strip().casefold())
                    if item_type == "found" else None
                )
                con = db()
                cur = con.cursor()
                fingerprint = report_fingerprint(
                    item_type, item_name, category, location, event_date
                )
                cur.execute("""
                    INSERT INTO lost_found_items (
                        user_id, item_type, item_name, category, description,
                        location, event_date, image_filename,
                        verification_question, verification_answer_hash, report_fingerprint
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (
                    session["user_id"], item_type, item_name, category,
                    description, location, event_date, image_filename,
                    verification_question if item_type == "found" else None,
                    answer_hash, fingerprint
                ))
                con.commit()
                cur.close()
                con.close()
                flash("Your item report has been published.", "success")
                return redirect(url_for("my_reports"))
            except mysql.connector.IntegrityError:
                try:
                    cur.close()
                    con.close()
                except Exception:
                    pass
                flash("This looks like a duplicate report. Your existing report is already on Campus Connect.", "error")
            except ValueError as exc:
                flash(str(exc), "error")
            except mysql.connector.Error:
                app.logger.exception("Could not save lost-and-found report")
                flash("Could not save your report. Please try again.", "error")
    return render_template("lost_found/report.html", categories=ITEM_CATEGORIES)


@app.route("/lost-found/item/<int:item_id>")
@login_required
def item_detail(item_id):
    item = get_item(item_id)
    if not item:
        abort(404)
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT c.*, u.full_name AS claimant_name
        FROM lost_found_claims c
        JOIN users u ON u.id=c.claimant_id
        WHERE c.item_id=%s AND c.claimant_id=%s
    """, (item_id, session["user_id"]))
    my_claim = cur.fetchone()
    is_owner = item["user_id"] == session["user_id"]
    owner_claims = []
    if is_owner:
        cur.execute("""
            SELECT c.*, u.full_name AS claimant_name, u.usn AS claimant_usn
            FROM lost_found_claims c
            JOIN users u ON u.id=c.claimant_id
            WHERE c.item_id=%s
            ORDER BY c.created_at DESC
        """, (item_id,))
        owner_claims = cur.fetchall()
    cur.close()
    con.close()
    return render_template(
        "lost_found/item_detail.html", item=item, my_claim=my_claim,
        is_owner=is_owner, owner_claims=owner_claims
    )


@app.route("/lost-found/item/<int:item_id>/claim", methods=["POST"])
@login_required
def claim_item(item_id):
    item = get_item(item_id)
    if not item:
        abort(404)
    if item["item_type"] != "found" or item["status"] != "open":
        flash("This found item is no longer accepting claims.", "error")
        return redirect(url_for("item_detail", item_id=item_id))
    if item["user_id"] == session["user_id"]:
        flash("You cannot claim an item you reported.", "error")
        return redirect(url_for("item_detail", item_id=item_id))

    answer = request.form.get("verification_answer", "").strip().casefold()
    message = request.form.get("message", "").strip()
    if not answer or not message:
        flash("Answer the ownership question and add a short message.", "error")
    elif not item["verification_answer_hash"] or not check_password_hash(
        item["verification_answer_hash"], answer
    ):
        flash("The ownership detail did not match. Please check your answer.", "error")
    else:
        con = db()
        cur = con.cursor()
        try:
            cur.execute("""
                INSERT INTO lost_found_claims (item_id, claimant_id, message)
                VALUES (%s,%s,%s)
            """, (item_id, session["user_id"], message))
            con.commit()
            notify_user(
                item["user_id"],
                f"{session.get('name', 'A student')} submitted a claim for {item['item_name']}.",
                "item_detail", item_id=item_id
            )
            flash("Your claim was sent to the person who reported this item.", "success")
        except mysql.connector.IntegrityError:
            con.rollback()
            flash("You have already submitted a claim for this item.", "error")
        finally:
            cur.close()
            con.close()
    return redirect(url_for("item_detail", item_id=item_id))


@app.route("/lost-found/reports")
@login_required
def my_reports():
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT i.*,
               (SELECT COUNT(*) FROM lost_found_claims c WHERE c.item_id=i.id AND c.status='pending') AS pending_claims
        FROM lost_found_items i
        WHERE i.user_id=%s
        ORDER BY i.created_at DESC
    """, (session["user_id"],))
    items = cur.fetchall()
    cur.close()
    con.close()
    return render_template("lost_found/my_reports.html", items=items)


@app.route("/lost-found/claims")
@login_required
def my_claims():
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT c.*, i.item_name, i.item_type, i.status AS item_status,
               i.id AS item_id, u.full_name AS reporter_name
        FROM lost_found_claims c
        JOIN lost_found_items i ON i.id=c.item_id
        JOIN users u ON u.id=i.user_id
        WHERE c.claimant_id=%s
        ORDER BY c.created_at DESC
    """, (session["user_id"],))
    claims = cur.fetchall()
    cur.close()
    con.close()
    return render_template("lost_found/my_claims.html", claims=claims)


@app.route("/lost-found/claim/<int:claim_id>/<action>", methods=["POST"])
@login_required
def review_claim(claim_id, action):
    if action not in ("approve", "reject"):
        abort(404)
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT c.*, i.user_id AS owner_id, i.id AS item_id,
               i.item_name, i.status AS item_status
        FROM lost_found_claims c
        JOIN lost_found_items i ON i.id=c.item_id
        WHERE c.id=%s
    """, (claim_id,))
    claim = cur.fetchone()
    if not claim:
        cur.close()
        con.close()
        abort(404)
    if claim["owner_id"] != session["user_id"]:
        cur.close()
        con.close()
        abort(403)
    if claim["status"] != "pending" or claim["item_status"] != "open":
        cur.close()
        con.close()
        flash("This claim has already been handled.", "error")
        return redirect(url_for("my_reports"))

    try:
        if action == "approve":
            cur.execute(
                "UPDATE lost_found_claims SET status='approved' WHERE id=%s",
                (claim_id,)
            )
            cur.execute(
                "UPDATE lost_found_items SET status='claimed' WHERE id=%s",
                (claim["item_id"],)
            )
            cur.execute("""
                UPDATE lost_found_claims SET status='rejected'
                WHERE item_id=%s AND id<>%s AND status='pending'
            """, (claim["item_id"], claim_id))
            notification = f"Your claim for {claim['item_name']} was approved."
        else:
            cur.execute(
                "UPDATE lost_found_claims SET status='rejected' WHERE id=%s",
                (claim_id,)
            )
            notification = f"Your claim for {claim['item_name']} was not approved."
        cur.execute("""
            INSERT INTO lost_found_notifications (user_id, message, link_url)
            VALUES (%s,%s,%s)
        """, (
            claim["claimant_id"], notification,
            url_for("item_detail", item_id=claim["item_id"])
        ))
        con.commit()
        flash("Claim updated successfully.", "success")
    except mysql.connector.Error:
        con.rollback()
        app.logger.exception("Could not update claim")
        flash("Could not update this claim. Please try again.", "error")
    finally:
        cur.close()
        con.close()
    return redirect(url_for("my_reports"))


@app.route("/lost-found/item/<int:item_id>/close", methods=["POST"])
@login_required
def close_item(item_id):
    # The finder may close an unresolved report, but cannot mark it returned.
    con = db()
    cur = con.cursor()
    cur.execute(
        "UPDATE lost_found_items SET status='closed' WHERE id=%s AND user_id=%s AND status='open'",
        (item_id, session["user_id"])
    )
    changed = cur.rowcount
    con.commit()
    cur.close()
    con.close()
    flash("Item report closed." if changed else "You cannot close this report.", "success" if changed else "error")
    return redirect(url_for("item_detail", item_id=item_id))


@app.route("/lost-found/claim/<int:claim_id>/confirm-return", methods=["POST"])
@login_required
def confirm_item_return(claim_id):
    """Only the approved claimant (the actual owner) can confirm receipt and trigger CRT."""
    con = db()
    cur = con.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT c.id AS claim_id, c.claimant_id, c.status AS claim_status,
                   i.id AS item_id, i.user_id AS finder_id, i.item_name, i.status AS item_status
            FROM lost_found_claims c
            JOIN lost_found_items i ON i.id=c.item_id
            WHERE c.id=%s FOR UPDATE
        """, (claim_id,))
        record = cur.fetchone()
        if not record:
            abort(404)
        if record["claimant_id"] != session["user_id"]:
            abort(403)
        if record["claim_status"] != "approved" or record["item_status"] != "claimed":
            flash("This item is not awaiting your return confirmation.", "error")
            return redirect(url_for("item_detail", item_id=record["item_id"]))

        cur.execute(
            "UPDATE lost_found_items SET status='returned' WHERE id=%s AND status='claimed'",
            (record["item_id"],)
        )
        ensure_crt_account(cur, record["finder_id"])
        cur.execute("""
            INSERT IGNORE INTO crt_transactions
                (user_id, item_id, transaction_type, points, description)
            VALUES (%s,%s,'found_item_return',%s,%s)
        """, (
            record["finder_id"], record["item_id"], CRT_FOUND_ITEM_POINTS,
            f"Returned found item: {record['item_name']}"
        ))
        awarded = cur.rowcount == 1
        if awarded:
            cur.execute("""
                UPDATE crt_accounts
                SET balance=balance+%s, lifetime_earned=lifetime_earned+%s
                WHERE user_id=%s
            """, (CRT_FOUND_ITEM_POINTS, CRT_FOUND_ITEM_POINTS, record["finder_id"]))
            cur.execute("""
                INSERT INTO lost_found_notifications (user_id, message, link_url)
                VALUES (%s,%s,%s)
            """, (
                record["finder_id"],
                f"The owner confirmed receiving {record['item_name']}. You earned {CRT_FOUND_ITEM_POINTS} CRT!",
                url_for("crt_dashboard")
            ))
        cur.execute("""
            INSERT INTO lost_found_notifications (user_id, message, link_url)
            VALUES (%s,%s,%s)
        """, (
            record["claimant_id"],
            f"You confirmed receiving {record['item_name']}. Thank you for using Campus Connect.",
            url_for("item_detail", item_id=record["item_id"])
        ))
        con.commit()
        flash(
            f"Return confirmed. The finder earned {CRT_FOUND_ITEM_POINTS} CRT points." if awarded
            else "Return confirmed. CRT points for this item were already recorded.",
            "success"
        )
    except mysql.connector.Error:
        con.rollback()
        app.logger.exception("Could not confirm item return or award CRT")
        flash("Could not confirm the return. Please try again.", "error")
    finally:
        cur.close()
        con.close()
    return redirect(url_for("my_claims"))


@app.route("/lost-found/notifications")
@login_required
def notifications():
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute("""
        SELECT * FROM lost_found_notifications
        WHERE user_id=%s ORDER BY created_at DESC LIMIT 50
    """, (session["user_id"],))
    notes = cur.fetchall()
    cur.execute(
        "UPDATE lost_found_notifications SET is_read=1 WHERE user_id=%s",
        (session["user_id"],)
    )
    con.commit()
    cur.close()
    con.close()
    return render_template("lost_found/notifications.html", notifications=notes)


# ------------------------------- CRT MODULE ---------------------------------

@app.route("/crt")
@login_required
def crt_dashboard():
    period = request.args.get("period", "weekly")
    if period not in ("weekly", "monthly"):
        period = "weekly"
    now = datetime.now()
    if period == "weekly":
        period_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        period_label = "This week"
    else:
        period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        period_label = now.strftime("%B %Y")

    con = db()
    cur = con.cursor(dictionary=True)
    ensure_crt_account(cur, session["user_id"])
    con.commit()
    cur.execute("SELECT balance, lifetime_earned FROM crt_accounts WHERE user_id=%s", (session["user_id"],))
    account = cur.fetchone() or {"balance": 0, "lifetime_earned": 0}
    level = crt_level_for(account["lifetime_earned"])
    cur.execute("""
        SELECT points, description, created_at
        FROM crt_transactions WHERE user_id=%s
        ORDER BY created_at DESC, id DESC LIMIT 15
    """, (session["user_id"],))
    transactions = cur.fetchall()
    cur.execute("""
        SELECT u.id, u.full_name, u.usn, SUM(t.points) AS period_points
        FROM crt_transactions t
        JOIN users u ON u.id=t.user_id
        WHERE t.created_at >= %s
        GROUP BY u.id, u.full_name, u.usn
        ORDER BY period_points DESC, u.full_name ASC
        LIMIT 20
    """, (period_start,))
    leaderboard = cur.fetchall()
    cur.close()
    con.close()

    next_level = level["next"]
    if next_level is None:
        progress = 100
    else:
        span = next_level - level["threshold"]
        progress = min(100, int((account["lifetime_earned"] - level["threshold"]) * 100 / span))
    return render_template(
        "crt/dashboard.html", account=account, level=level, next_level=next_level,
        progress=progress, transactions=transactions, leaderboard=leaderboard,
        period=period, period_label=period_label,
        certificate_levels=CRT_CERTIFICATE_LEVELS
    )


@app.route("/crt/certificate/<int:threshold>")
@login_required
def crt_certificate(threshold):
    certificate = next((item for item in CRT_CERTIFICATE_LEVELS if item["threshold"] == threshold), None)
    if not certificate:
        abort(404)
    con = db()
    cur = con.cursor(dictionary=True)
    ensure_crt_account(cur, session["user_id"])
    con.commit()
    cur.execute("SELECT lifetime_earned FROM crt_accounts WHERE user_id=%s", (session["user_id"],))
    account = cur.fetchone() or {"lifetime_earned": 0}
    cur.close()
    con.close()
    if account["lifetime_earned"] < threshold:
        abort(403)
    return render_template(
        "crt/certificate.html", certificate=certificate,
        name=session.get("name", "Student"), usn=session.get("usn", ""),
        lifetime_earned=account["lifetime_earned"], issued_on=datetime.now().strftime("%d %B %Y")
    )


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


# ---------------------------- FIND TEAMMATES -----------------------------

@app.route("/teammates/dashboard")
@login_required
def teammate_dashboard():
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT COUNT(*) AS project_count FROM teammate_projects WHERE owner_id=%s", (session["user_id"],))
    project_count = cur.fetchone()["project_count"]
    cur.execute("""SELECT COUNT(*) AS pending_received FROM teammate_applications a
        JOIN teammate_projects p ON p.id=a.project_id
        WHERE p.owner_id=%s AND a.status='pending'""", (session["user_id"],))
    pending_received = cur.fetchone()["pending_received"]
    cur.execute("SELECT COUNT(*) AS sent_count FROM teammate_applications WHERE applicant_id=%s", (session["user_id"],))
    sent_count = cur.fetchone()["sent_count"]
    cur.execute("""SELECT p.*,u.full_name AS owner_name FROM teammate_projects p
        JOIN users u ON u.id=p.owner_id WHERE p.status='open'
        ORDER BY p.created_at DESC LIMIT 4""")
    recent_projects = cur.fetchall()
    cur.close(); con.close()
    return render_template("campus/teammate_dashboard.html", project_count=project_count,
                           pending_received=pending_received, sent_count=sent_count,
                           recent_projects=recent_projects)


@app.route("/teammates")
@login_required
def teammates():
    q = request.args.get("q", "").strip()[:100]
    skill = request.args.get("skill", "").strip()[:80]
    department = request.args.get("department", "").strip()[:80]
    conditions, params = ["p.status='open'"], []
    if q:
        conditions.append("(p.title LIKE %s OR p.description LIKE %s OR p.skills LIKE %s)")
        params.extend([f"%{q}%"] * 3)
    if skill:
        conditions.append("p.skills LIKE %s")
        params.append(f"%{skill}%")
    if department:
        conditions.append("p.department=%s")
        params.append(department)
    con = db()
    cur = con.cursor(dictionary=True)
    cur.execute(f"""SELECT p.*, u.full_name AS owner_name, u.usn AS owner_usn,
        a.status AS my_application FROM teammate_projects p
        JOIN users u ON u.id=p.owner_id
        LEFT JOIN teammate_applications a ON a.project_id=p.id AND a.applicant_id=%s
        WHERE {' AND '.join(conditions)} ORDER BY p.created_at DESC""",
        tuple([session["user_id"]] + params))
    projects = cur.fetchall()
    cur.execute("SELECT DISTINCT department FROM users ORDER BY department")
    departments = [r["department"] for r in cur.fetchall()]
    cur.close(); con.close()
    return render_template("campus/teammates.html", projects=projects, q=q, skill=skill,
                           department=department, departments=departments)


@app.route("/teammates/projects/new", methods=["GET", "POST"])
@login_required
def teammate_project_new():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        skills = request.form.get("skills", "").strip()
        team_size_raw = request.form.get("team_size", "4")
        if not title or len(title) > 120 or not description or len(description) > 3000:
            flash("Add a project title and a description (up to 3,000 characters).", "error")
        elif not skills or len(skills) > 255:
            flash("List the skills your team needs (up to 255 characters).", "error")
        elif not team_size_raw.isdigit() or not 2 <= int(team_size_raw) <= 20:
            flash("Team size must be between 2 and 20.", "error")
        else:
            con = db(); cur = con.cursor()
            cur.execute("SELECT department, year_of_study FROM users WHERE id=%s", (session["user_id"],))
            profile = cur.fetchone()
            cur.execute("""INSERT INTO teammate_projects
                (owner_id,title,description,skills,department,year_of_study,team_size)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (session["user_id"], title, description, skills, profile[0], profile[1], int(team_size_raw)))
            con.commit(); cur.close(); con.close()
            flash("Your project is now open for teammates.", "success")
            return redirect(url_for("teammates"))
    return render_template("campus/project_new.html")


@app.route("/teammates/projects/<int:project_id>/apply", methods=["POST"])
@login_required
def teammate_apply(project_id):
    message = request.form.get("message", "").strip()
    if not message or len(message) > 600:
        flash("Write a short introduction (up to 600 characters) to apply.", "error")
        return redirect(url_for("teammates"))
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT owner_id,status FROM teammate_projects WHERE id=%s", (project_id,))
    project = cur.fetchone()
    if not project or project["status"] != "open":
        cur.close(); con.close(); abort(404)
    if project["owner_id"] == session["user_id"]:
        cur.close(); con.close(); abort(403)
    try:
        cur.execute("INSERT INTO teammate_applications (project_id,applicant_id,message) VALUES (%s,%s,%s)",
                    (project_id, session["user_id"], message))
        con.commit(); flash("Application sent to the project owner.", "success")
    except mysql.connector.IntegrityError:
        con.rollback(); flash("You have already applied to this project.", "error")
    finally:
        cur.close(); con.close()
    return redirect(url_for("teammates"))


@app.route("/teammates/mine")
@login_required
def teammate_mine():
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT * FROM teammate_projects WHERE owner_id=%s ORDER BY created_at DESC", (session["user_id"],))
    projects = cur.fetchall()
    cur.execute("""SELECT a.*, p.title AS project_title, p.owner_id, u.full_name AS applicant_name,
        u.usn AS applicant_usn, u.department, u.year_of_study
        FROM teammate_applications a JOIN teammate_projects p ON p.id=a.project_id
        JOIN users u ON u.id=a.applicant_id WHERE p.owner_id=%s OR a.applicant_id=%s
        ORDER BY a.created_at DESC""", (session["user_id"], session["user_id"]))
    applications = cur.fetchall()
    cur.close(); con.close()
    return render_template("campus/teammate_mine.html", projects=projects, applications=applications)


@app.route("/teammates/projects/<int:project_id>/status", methods=["POST"])
@login_required
def teammate_project_status(project_id):
    status = request.form.get("status")
    if status not in ("open", "closed"):
        abort(400)
    con = db(); cur = con.cursor()
    cur.execute("UPDATE teammate_projects SET status=%s WHERE id=%s AND owner_id=%s",
                (status, project_id, session["user_id"]))
    changed = cur.rowcount; con.commit(); cur.close(); con.close()
    if not changed: abort(404)
    flash("Project status updated.", "success")
    return redirect(url_for("teammate_mine"))


@app.route("/teammates/applications/<int:application_id>/<action>", methods=["POST"])
@login_required
def teammate_application_action(application_id, action):
    new_status = {"accept": "accepted", "decline": "declined"}.get(action)
    if not new_status: abort(404)
    con = db(); cur = con.cursor()
    cur.execute("""UPDATE teammate_applications a JOIN teammate_projects p ON p.id=a.project_id
        SET a.status=%s WHERE a.id=%s AND p.owner_id=%s AND a.status='pending'""",
        (new_status, application_id, session["user_id"]))
    changed = cur.rowcount; con.commit(); cur.close(); con.close()
    if not changed:
        flash("That application is no longer pending or you do not manage it.", "error")
    else:
        flash(f"Application {new_status}.", "success")
    return redirect(url_for("teammate_mine"))


# ------------------------------ CANTEEN ----------------------------------

def is_canteen_staff_session():
    return bool(session.get("chef_id") or session.get("role") in CANTEEN_OPERATOR_ROLES)


def canteen_staff_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if session.get("chef_id"):
            con = db(); cur = con.cursor()
            cur.execute("SELECT is_active FROM canteen_staff WHERE id=%s", (session["chef_id"],))
            chef = cur.fetchone(); cur.close(); con.close()
            if not chef or not chef[0]:
                session.clear()
                flash("This chef account is inactive. Contact the administrator.", "error")
                return redirect(url_for("canteen_operator_login"))
            return fn(*args, **kwargs)
        if not session.get("user_id"):
            flash("Sign in with your chef account to continue.", "error")
            return redirect(url_for("canteen_operator_login"))
        if session.get("role") not in CANTEEN_OPERATOR_ROLES:
            abort(403)
        return fn(*args, **kwargs)
    return wrapped


def canteen_access_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if session.get("chef_id"):
            con = db(); cur = con.cursor()
            cur.execute("SELECT is_active FROM canteen_staff WHERE id=%s", (session["chef_id"],))
            chef = cur.fetchone(); cur.close(); con.close()
            if chef and chef[0]:
                return fn(*args, **kwargs)
            session.clear()
        if not session.get("user_id"):
            flash("Please log in to continue.", "error")
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped


@app.route("/canteen/operator/signup", methods=["GET", "POST"])
def canteen_operator_signup():
    """Register a separate chef account without creating a student account."""
    if session.get("chef_id"):
        return redirect(url_for("canteen_staff_dashboard"))

    if request.method == "POST":
        chef_id = request.form.get("chef_id", "").strip().upper()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", chef_id):
            flash("Chef ID must be 3 to 40 characters and use only letters, numbers, hyphens or underscores.", "error")
        elif not full_name or len(full_name) > 100:
            flash("Enter your full name (up to 100 characters).", "error")
        elif len(password) < 8:
            flash("Password must contain at least 8 characters.", "error")
        elif password != confirm_password:
            flash("Passwords do not match.", "error")
        else:
            con = db()
            cur = con.cursor()
            try:
                cur.execute(
                    "INSERT INTO canteen_staff (chef_id, full_name, password_hash) VALUES (%s, %s, %s)",
                    (chef_id, full_name, generate_password_hash(password)),
                )
                con.commit()
                flash("Chef account created. Sign in with your new Chef ID.", "success")
                return redirect(url_for("canteen_operator_login"))
            except mysql.connector.IntegrityError:
                con.rollback()
                flash("That Chef ID is already registered. Please choose another one.", "error")
            except mysql.connector.Error:
                con.rollback()
                app.logger.exception("Chef signup failed")
                flash("We could not create your chef account. Check the database connection and try again.", "error")
            finally:
                cur.close()
                con.close()

    return render_template("canteen/operator_signup.html")


@app.route("/canteen/operator/login", methods=["GET", "POST"])
def canteen_operator_login():
    if session.get("chef_id") or (session.get("user_id") and session.get("role") in CANTEEN_OPERATOR_ROLES):
        return redirect(url_for("canteen_staff_dashboard"))
    if request.method == "POST":
        chef_id = request.form.get("chef_id", "").strip().upper()
        password = request.form.get("password", "")
        con = db(); cur = con.cursor(dictionary=True)
        cur.execute("SELECT * FROM canteen_staff WHERE chef_id=%s AND is_active=1", (chef_id,))
        chef = cur.fetchone()
        if chef and check_password_hash(chef["password_hash"], password):
            session.clear()
            session["chef_id"] = chef["id"]
            session["chef_code"] = chef["chef_id"]
            session["name"] = chef["full_name"]
            session["role"] = "chef"
            cur.close(); con.close()
            return redirect(url_for("canteen_staff_dashboard"))
        # Backward compatibility for existing authorized operator accounts.
        cur.execute("SELECT * FROM users WHERE usn=%s", (chef_id,))
        user = cur.fetchone()
        cur.close(); con.close()
        if user and check_password_hash(user["password_hash"], password) and user["role"] in CANTEEN_OPERATOR_ROLES:
            session.clear()
            session["user_id"] = user["id"]
            session["usn"] = user["usn"]
            session["name"] = user["full_name"]
            session["role"] = user["role"]
            return redirect(url_for("canteen_staff_dashboard"))
        flash("Incorrect Chef ID or password, or this account is inactive.", "error")
    return render_template("canteen/operator_login.html")


@app.route("/canteen/operator/logout")
def canteen_operator_logout():
    session.clear()
    flash("You have been signed out of the chef portal.", "success")
    return redirect(url_for("canteen_operator_login"))

@app.route("/canteen")
@canteen_access_required
def canteen_menu():
    category = request.args.get("category", "").strip()[:50]
    q = request.args.get("q", "").strip()[:100]
    clauses, params = ["is_available=1"], []
    if category:
        clauses.append("category=%s"); params.append(category)
    if q:
        clauses.append("(name LIKE %s OR description LIKE %s)"); params.extend([f"%{q}%"] * 2)
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute(f"SELECT * FROM canteen_menu_items WHERE {' AND '.join(clauses)} ORDER BY category,name", tuple(params))
    items = cur.fetchall()
    cur.execute("SELECT DISTINCT category FROM canteen_menu_items WHERE is_available=1 ORDER BY category")
    categories = [r["category"] for r in cur.fetchall()]
    cur.close(); con.close()
    cart = session.get("canteen_cart", {})
    return render_template("campus/canteen.html", items=items, categories=categories,
                           category=category, q=q, cart=cart, staff=is_canteen_staff_session())


@app.route("/canteen/staff")
@app.route("/canteen/manage")
@canteen_staff_required
def canteen_staff_dashboard():
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT COUNT(*) AS total_items, SUM(is_available=1) AS available_items FROM canteen_menu_items")
    menu_stats = cur.fetchone() or {}
    cur.execute("""SELECT COUNT(*) AS total_orders,
        SUM(status IN ('placed','preparing','ready')) AS active_orders,
        SUM(payment_status='pending' AND status!='cancelled') AS unpaid_orders
        FROM canteen_orders""")
    order_stats = cur.fetchone() or {}
    cur.execute("""SELECT o.*,u.full_name,u.usn FROM canteen_orders o JOIN users u ON u.id=o.user_id
        ORDER BY o.created_at DESC LIMIT 6""")
    recent_orders = cur.fetchall()
    cur.close(); con.close()
    return render_template("campus/canteen_staff_dashboard.html", menu_stats=menu_stats,
                           order_stats=order_stats, recent_orders=recent_orders)


@app.route("/canteen/cart", methods=["POST"])
@login_required
def canteen_cart():
    item_id = request.form.get("item_id", type=int)
    quantity = request.form.get("quantity", type=int)
    if not item_id or not quantity or quantity < 1 or quantity > 20:
        flash("Choose a quantity between 1 and 20.", "error")
    else:
        con = db(); cur = con.cursor()
        cur.execute("SELECT id FROM canteen_menu_items WHERE id=%s AND is_available=1", (item_id,))
        if cur.fetchone():
            cart = session.get("canteen_cart", {})
            cart[str(item_id)] = min(20, int(cart.get(str(item_id), 0)) + quantity)
            session["canteen_cart"] = cart
            flash("Added to your order.", "success")
        else:
            flash("That menu item is currently unavailable.", "error")
        cur.close(); con.close()
    return redirect(url_for("canteen_menu"))


@app.route("/canteen/cart/<int:item_id>/remove", methods=["POST"])
@login_required
def canteen_cart_remove(item_id):
    cart = session.get("canteen_cart", {}); cart.pop(str(item_id), None); session["canteen_cart"] = cart
    return redirect(url_for("canteen_checkout"))


@app.route("/canteen/checkout", methods=["GET", "POST"])
@login_required
def canteen_checkout():
    cart = session.get("canteen_cart", {})
    con = db(); cur = con.cursor(dictionary=True)
    lines = []
    if cart:
        ids = [int(k) for k in cart.keys() if str(k).isdigit()]
        if ids:
            marks = ",".join(["%s"] * len(ids))
            cur.execute(f"SELECT id,name,price FROM canteen_menu_items WHERE is_available=1 AND id IN ({marks})", tuple(ids))
            for row in cur.fetchall():
                qty = min(20, max(1, int(cart.get(str(row["id"]), 1))))
                lines.append({**row, "quantity": qty, "line_total": row["price"] * qty})
    if request.method == "POST":
        method = request.form.get("payment_method")
        note = request.form.get("pickup_note", "").strip()
        if not lines:
            flash("Your cart is empty or an item became unavailable.", "error")
        elif method not in ("cash", "upi_at_counter", "razorpay") or len(note) > 255 or (method == "razorpay" and not razorpay_enabled()):
            flash("Choose a supported payment option and keep the pickup note under 255 characters.", "error")
        elif method == "razorpay" and sum((line["line_total"] for line in lines), start=Decimal("0.00")) < Decimal("1.00"):
            flash("Online payments must total at least ₹1.00.", "error")
        else:
            total = sum((line["line_total"] for line in lines), start=0)
            code = uuid.uuid4().hex[:10].upper()
            try:
                cur.execute("INSERT INTO canteen_orders (user_id,order_code,total,payment_method,pickup_note) VALUES (%s,%s,%s,%s,%s)",
                            (session["user_id"], code, total, method, note))
                order_id = cur.lastrowid
                for line in lines:
                    cur.execute("INSERT INTO canteen_order_items (order_id,menu_item_id,item_name,unit_price,quantity,line_total) VALUES (%s,%s,%s,%s,%s,%s)",
                                (order_id, line["id"], line["name"], line["price"], line["quantity"], line["line_total"]))
                con.commit(); session["canteen_cart"] = {}
                cur.close(); con.close()
                if method == "razorpay":
                    try:
                        create_razorpay_order({"id": order_id, "order_code": code, "total": total, "user_id": session["user_id"]})
                        flash(f"Order {code} placed. Complete payment securely to confirm it.", "success")
                    except (RuntimeError, ValueError):
                        app.logger.exception("Unable to create Razorpay order for canteen order %s", code)
                        con = db(); failed_cur = con.cursor()
                        failed_cur.execute("UPDATE canteen_orders SET payment_status='failed' WHERE id=%s AND payment_status='pending'", (order_id,))
                        con.commit(); failed_cur.close(); con.close()
                        flash("Your order was saved, but online payment could not start. Open the order to retry.", "error")
                else:
                    flash(f"Order {code} placed. Payment is due at the counter.", "success")
                return redirect(url_for("canteen_order_detail", order_id=order_id))
            except mysql.connector.Error:
                con.rollback(); flash("We could not place your order. Please try again.", "error")
    total = sum((line["line_total"] for line in lines), start=0)
    cur.close(); con.close()
    return render_template("campus/canteen_checkout.html", lines=lines, total=total,
                           razorpay_enabled=razorpay_enabled())


@app.route("/canteen/orders")
@canteen_access_required
def canteen_orders():
    con = db(); cur = con.cursor(dictionary=True)
    is_staff = is_canteen_staff_session()
    if is_staff:
        cur.execute("""SELECT o.*,u.full_name,u.usn FROM canteen_orders o JOIN users u ON u.id=o.user_id
            ORDER BY FIELD(o.status,'placed','preparing','ready','completed','cancelled'),o.created_at""")
    else:
        cur.execute("SELECT * FROM canteen_orders WHERE user_id=%s ORDER BY created_at DESC", (session["user_id"],))
    orders = cur.fetchall(); cur.close(); con.close()
    return render_template("campus/canteen_orders.html", orders=orders, staff=is_staff)


@app.route("/canteen/orders/<int:order_id>")
@canteen_access_required
def canteen_order_detail(order_id):
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("""SELECT o.*,u.full_name,u.college_email FROM canteen_orders o
        JOIN users u ON u.id=o.user_id WHERE o.id=%s""", (order_id,)); order = cur.fetchone()
    if not order or (not is_canteen_staff_session() and order["user_id"] != session.get("user_id")):
        cur.close(); con.close(); abort(404)
    cur.execute("SELECT * FROM canteen_order_items WHERE order_id=%s ORDER BY id", (order_id,)); lines = cur.fetchall()
    cur.close(); con.close()
    gateway_checkout = None
    if (order["payment_method"] == "razorpay" and order["payment_status"] == "pending"
            and order["status"] not in ("cancelled", "completed") and order["gateway_order_id"]
            and not is_canteen_staff_session() and order["user_id"] == session.get("user_id") and razorpay_enabled()):
        gateway_checkout = {
            "key": app.config["RAZORPAY_KEY_ID"],
            "order_id": order["gateway_order_id"],
            "amount": int(Decimal(str(order["total"])) * 100),
            "currency": "INR",
            "name": "Campus Connect Canteen",
            "description": f"Order {order['order_code']}",
            "prefill": {"name": order["full_name"], "email": order["college_email"]},
            "verify_url": url_for("canteen_order_verify_payment", order_id=order_id),
        }
    return render_template("campus/canteen_order_detail.html", order=order, lines=lines,
                           staff=is_canteen_staff_session(), gateway_checkout=gateway_checkout)


@app.route("/canteen/orders/<int:order_id>/pay", methods=["POST"])
@login_required
def canteen_order_pay(order_id):
    if not razorpay_enabled():
        flash("Online checkout is not configured yet. Please use a counter payment method.", "error")
        return redirect(url_for("canteen_order_detail", order_id=order_id))
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT id,user_id,order_code,total,payment_method,payment_status,status FROM canteen_orders WHERE id=%s", (order_id,))
    order = cur.fetchone(); cur.close(); con.close()
    if not order or order["user_id"] != session["user_id"]:
        abort(404)
    if order["payment_method"] != "razorpay" or order["payment_status"] == "paid" or order["status"] in ("cancelled", "completed"):
        flash("This order cannot be paid online.", "error")
        return redirect(url_for("canteen_order_detail", order_id=order_id))
    try:
        create_razorpay_order(order)
        flash("Secure checkout is ready. Complete payment to update your order.", "success")
    except (RuntimeError, ValueError):
        app.logger.exception("Unable to start Razorpay checkout for canteen order %s", order["order_code"])
        flash("Online checkout could not start. Please try again or choose a counter payment on a new order.", "error")
    return redirect(url_for("canteen_order_detail", order_id=order_id))


@app.route("/canteen/orders/<int:order_id>/verify-payment", methods=["POST"])
@login_required
def canteen_order_verify_payment(order_id):
    payment_id = request.form.get("razorpay_payment_id", "").strip()
    gateway_order_id = request.form.get("razorpay_order_id", "").strip()
    signature = request.form.get("razorpay_signature", "").strip()
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT * FROM canteen_orders WHERE id=%s AND user_id=%s", (order_id, session["user_id"]))
    order = cur.fetchone()
    if not order:
        cur.close(); con.close(); abort(404)
    if (order["payment_method"] != "razorpay" or not order["gateway_order_id"]
            or gateway_order_id != order["gateway_order_id"] or not payment_id or not signature):
        cur.close(); con.close(); abort(400)
    signed_payload = f"{order['gateway_order_id']}|{payment_id}".encode("utf-8")
    expected = hmac.new(app.config["RAZORPAY_KEY_SECRET"].encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        cur.close(); con.close(); abort(400)
    cur.close(); con.close()
    try:
        payment = razorpay_api_request("GET", f"payments/{quote(payment_id, safe='')}")
    except RuntimeError:
        flash("Payment was received by checkout, but confirmation is still processing. Refresh this order shortly.", "error")
        return redirect(url_for("canteen_order_detail", order_id=order_id))
    expected_amount = int(Decimal(str(order["total"])) * 100)
    if (payment.get("id") != payment_id or payment.get("order_id") != order["gateway_order_id"] or payment.get("amount") != expected_amount
            or payment.get("currency") != "INR"):
        abort(400)
    con = db(); cur = con.cursor()
    if payment.get("status") == "captured":
        cur.execute("""UPDATE canteen_orders SET payment_status='paid',gateway_payment_id=%s
            WHERE id=%s AND gateway_order_id=%s AND payment_status!='paid'""",
            (payment_id, order_id, gateway_order_id))
        message = "Online payment confirmed. Your canteen order is paid."
    elif payment.get("status") == "failed":
        cur.execute("""UPDATE canteen_orders SET payment_status='failed',gateway_payment_id=%s
            WHERE id=%s AND gateway_order_id=%s AND payment_status!='paid'""",
            (payment_id, order_id, gateway_order_id))
        message = "Payment did not complete. You can retry from this order."
    else:
        message = "Payment is authorized and awaiting capture. This order will update when capture is confirmed."
    con.commit(); cur.close(); con.close(); flash(message, "success" if payment.get("status") == "captured" else "error")
    return redirect(url_for("canteen_order_detail", order_id=order_id))


@app.route("/canteen/payments/razorpay/webhook", methods=["POST"])
def razorpay_webhook():
    secret = app.config.get("RAZORPAY_WEBHOOK_SECRET")
    signature = request.headers.get("X-Razorpay-Signature", "")
    raw_body = request.get_data(cache=True)
    if not secret or not signature:
        abort(400)
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        abort(400)
    try:
        event = request.get_json(force=True)
        if not isinstance(event, dict):
            abort(400)
        event_type = event.get("event")
        payment = event["payload"]["payment"]["entity"]
    except (TypeError, KeyError, ValueError):
        abort(400)
    if not isinstance(payment, dict):
        abort(400)
    if event_type not in ("payment.captured", "payment.failed"):
        return "ignored", 200
    gateway_order_id = payment.get("order_id")
    payment_id = payment.get("id")
    if not gateway_order_id or not payment_id:
        abort(400)
    con = db(); cur = con.cursor(dictionary=True)
    cur.execute("SELECT id,total,status,payment_status FROM canteen_orders WHERE gateway_order_id=%s", (gateway_order_id,))
    order = cur.fetchone()
    if not order:
        cur.close(); con.close(); return "unknown order", 404
    expected_amount = int(Decimal(str(order["total"])) * 100)
    if payment.get("amount") != expected_amount or payment.get("currency") != "INR":
        cur.close(); con.close(); abort(400)
    cur.close()
    cur = con.cursor()
    if event_type == "payment.captured" and payment.get("status") == "captured":
        cur.execute("""UPDATE canteen_orders SET payment_status='paid',gateway_payment_id=%s
            WHERE id=%s AND payment_status!='paid'""", (payment_id, order["id"]))
    elif event_type == "payment.failed" and payment.get("status") == "failed":
        cur.execute("""UPDATE canteen_orders SET payment_status='failed',gateway_payment_id=%s
            WHERE id=%s AND payment_status NOT IN ('paid','failed')""", (payment_id, order["id"]))
    con.commit(); cur.close(); con.close()
    return "ok", 200


@app.route("/canteen/orders/<int:order_id>/status", methods=["POST"])
@canteen_staff_required
def canteen_order_status(order_id):
    status = request.form.get("status")
    if status not in ("preparing", "ready", "completed", "cancelled"): abort(400)
    con = db(); cur = con.cursor()
    cur.execute("""UPDATE canteen_orders SET status=%s WHERE id=%s
        AND status IN ('placed','preparing','ready') AND (%s!='cancelled' OR payment_status!='paid')""",
                (status, order_id, status))
    changed = cur.rowcount; con.commit(); cur.close(); con.close()
    if not changed: flash("This order can no longer be updated.", "error")
    else: flash("Order status updated.", "success")
    return redirect(url_for("canteen_order_detail", order_id=order_id))


@app.route("/canteen/orders/<int:order_id>/payment", methods=["POST"])
@canteen_staff_required
def canteen_order_payment(order_id):
    con = db(); cur = con.cursor()
    cur.execute("""UPDATE canteen_orders SET payment_status='paid' WHERE id=%s AND payment_status='pending'
        AND payment_method IN ('cash','upi_at_counter') AND status!='cancelled'""", (order_id,))
    changed = cur.rowcount; con.commit(); cur.close(); con.close()
    if not changed: flash("Payment could not be marked paid for this order.", "error")
    else: flash("Payment marked as received at the counter.", "success")
    return redirect(url_for("canteen_order_detail", order_id=order_id))


@app.route("/canteen/manage/menu", methods=["GET", "POST"])
@canteen_staff_required
def canteen_manage():
    if request.method == "POST":
        item_id = request.form.get("item_id", type=int)
        action = request.form.get("action", "save")
        if action == "toggle" and item_id:
            con = db(); cur = con.cursor(); cur.execute("UPDATE canteen_menu_items SET is_available=NOT is_available WHERE id=%s", (item_id,)); con.commit(); cur.close(); con.close()
            flash("Menu availability updated.", "success"); return redirect(url_for("canteen_manage"))
        name = request.form.get("name", "").strip(); category = request.form.get("category", "").strip()
        description = request.form.get("description", "").strip(); price_raw = request.form.get("price", "").strip()
        try: price = Decimal(price_raw).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError): price = Decimal("-1")
        if not name or len(name) > 100 or not category or len(category) > 50 or len(description) > 255 or not price.is_finite() or not 0 <= price <= 100000:
            flash("Enter a name, category, description up to 255 characters, and a valid price.", "error")
        else:
            con = db(); cur = con.cursor()
            if item_id:
                cur.execute("UPDATE canteen_menu_items SET name=%s,description=%s,category=%s,price=%s WHERE id=%s", (name,description,category,price,item_id))
            else:
                if session.get("chef_id"):
                    cur.execute("INSERT INTO canteen_menu_items (name,description,category,price,created_by,created_by_chef_id) VALUES (%s,%s,%s,%s,NULL,%s)", (name,description,category,price,session["chef_id"]))
                else:
                    cur.execute("INSERT INTO canteen_menu_items (name,description,category,price,created_by) VALUES (%s,%s,%s,%s,%s)", (name,description,category,price,session["user_id"]))
            con.commit(); cur.close(); con.close(); flash("Menu item saved.", "success")
            return redirect(url_for("canteen_manage"))
    con = db(); cur = con.cursor(dictionary=True); cur.execute("SELECT * FROM canteen_menu_items ORDER BY category,name")
    items = cur.fetchall(); cur.close(); con.close()
    return render_template("campus/canteen_manage.html", items=items)


@app.errorhandler(413)
def upload_too_large(_error):
    flash("Image is too large. Please choose an image under 5 MB.", "error")
    return redirect(url_for("report_item"))


if __name__ == "__main__":
    init_db()
    app.run(debug=True)
