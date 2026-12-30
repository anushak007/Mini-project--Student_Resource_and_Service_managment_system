from getpass import getpass

from werkzeug.security import generate_password_hash
from app import db, init_db


def main():
    init_db()
    chef_id = input("Choose a Chef ID: ").strip().upper()
    full_name = input("Chef full name: ").strip()
    password = getpass("Create password (minimum 8 characters): ")
    confirm = getpass("Confirm password: ")

    if not chef_id or len(chef_id) > 40:
        raise SystemExit("Chef ID must contain 1 to 40 characters.")
    if not full_name or len(full_name) > 100:
        raise SystemExit("Enter a name with up to 100 characters.")
    if len(password) < 8:
        raise SystemExit("Password must be at least 8 characters long.")
    if password != confirm:
        raise SystemExit("Passwords do not match.")

    con = db()
    cur = con.cursor()
    try:
        cur.execute(
            "INSERT INTO canteen_staff (chef_id, full_name, password_hash) VALUES (%s, %s, %s)",
            (chef_id, full_name, generate_password_hash(password)),
        )
        con.commit()
        print(f"Chef account created successfully. Chef ID: {chef_id}")
    except Exception:
        con.rollback()
        raise
    finally:
        cur.close()
        con.close()


if __name__ == "__main__":
    main()
