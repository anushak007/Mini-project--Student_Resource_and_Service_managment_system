# Campus Connect

Campus Connect is a Flask + MySQL student portal with authentication, Lost & Found, Find Teammates, Canteen Ordering and CRT modules.

## Included
- USN/password signup and login
- Forgot-password email OTP and password reset
- Lost & Found overview
- Separate Lost Items and Found Items listings with search and filters
- Report an item with optional photo upload
- Found-item ownership question (answer is stored as a password hash)
- Claim submission and reporter approval/rejection
- My Reports, My Claims and notifications
- CRT (Campus Reward Tokens): 30 points for a found-item report only after the actual owner confirms physical receipt
- Duplicate report fingerprint protection and a database-level one-award-per-item constraint
- Weekly and monthly leaderboards based on verified CRT transactions
- Lifetime achievement levels: Beginner, Bronze, Silver, Gold and Platinum
- Printable digital achievement certificates (use Print → Save as PDF)
- Separate Find Teammates workspace with project posts, skill/department search, join applications, and owner controls
- Separate canteen student portal and independent Chef Portal with Chef ID/password accounts; chef menu changes publish directly to the student menu, which supports cart, pickup orders, and checkout
- Responsive layout using the existing Campus Connect navy/blue theme

## Requirements
- Python 3.10+
- MySQL Server
- macOS, Linux or Windows

## 1. Create a virtual environment (macOS)

Open Terminal in the project folder and run:

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

If you open a new Terminal window later, activate it again with `source venv/bin/activate`. On Windows, create and activate the environment with:

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

## 2. Dependencies

The required Python packages are listed in `requirements.txt`. Install them with `pip install -r requirements.txt`.

## 3. Create the database

Start MySQL, then run:

```bash
mysql -u root -p
```

Inside the MySQL prompt:

```sql
CREATE DATABASE IF NOT EXISTS campus_connect;
EXIT;
```

Import the starter schema if desired:

```bash
mysql -u root -p campus_connect < schema.sql
```

The application creates the module tables automatically when it starts. Existing user accounts and Lost & Found records are retained. The first run also adds the CRT, teammate and canteen tables and safely migrates user roles, canteen payment columns, and the duplicate-report fingerprint column/index.

## 4. Configure database connection

The defaults are:
- host: `localhost`
- user: `root`
- password: empty
- database: `campus_connect`

If your MySQL root account has a password, set it before starting Flask:

```bash
export DB_HOST="localhost"
export DB_USER="root"
export DB_PASSWORD="your_mysql_password"
export DB_NAME="campus_connect"
```

Do not commit real passwords or secret keys to Git.

## 5. Run the application

```bash
python app.py
```

Open:
- Main dashboard: http://127.0.0.1:5000/dashboard
- Lost & Found: http://127.0.0.1:5000/lost-found

Log in with an existing Campus Connect account. If you do not have one, create an account from the signup page.

## Image uploads
- Accepted: PNG, JPG, JPEG and WEBP
- Maximum upload size: 5 MB
- Stored under `static/uploads/lost_found/`

## Find Teammates
- Open the Find Teammates platform from the main campus dashboard. Its own overview, project discovery, and project management navigation are separate from the canteen portal.
- Students can post projects with a description, requested skills and target team size, search open projects, and apply with a short introduction.
- Project owners can review, accept or decline applications and close/reopen project posts.
- Department and year are taken from each student's existing account profile. Assignments are coordinated by the students; the module does not provide chat or enforce final team capacity.

## Chef portal setup
- Start the Flask app and open `http://127.0.0.1:5000/canteen/operator/signup` to register a chef account.
- After signup, open `http://127.0.0.1:5000/canteen/operator/login` and sign in with the Chef ID and password.
- The first application start creates the `canteen_staff` table and migrates the menu creator columns without deleting existing menu records.
- Self-registration is enabled for this college project demo. Before deploying publicly, restrict chef account creation to authorized canteen staff or an administrator.

## Canteen ordering
- Students use the Canteen Student Portal to browse the live menu, cart items, and place orders. Canteen operators use the separate Canteen Operator Portal to add/edit items, set prices, hide unavailable items, and manage the pickup order queue. Saving an available item publishes it to the student portal immediately.
- Chefs can create an account from `/canteen/operator/signup` using their name, a unique Chef ID and a password. They then sign in at `/canteen/operator/login`. Chef accounts are stored separately in `canteen_staff`, not in the student `users` table. The terminal utility `python create_chef.py` is also included for administrator-created accounts. Existing authorized `canteen`, `staff` and `admin` user accounts can still sign in for backward compatibility.
- Students add available items to a session cart, submit pickup orders, and follow order status. The order stores item name and price snapshots so later menu edits do not change an existing receipt.
- Students can pay cash or UPI at the counter, or use Razorpay Checkout when configured. Counter payments remain pending until canteen staff marks them received. Online orders are created on the server from database prices; the app verifies the checkout signature and fetches the payment to confirm order, amount, currency, and captured status before marking an order paid. Signed `payment.captured` and `payment.failed` webhooks update payment state as a backup.
- To enable online checkout, export your Razorpay **test mode** key ID and key secret before starting Flask (the app does not automatically load `.env` files): `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`. Keep the secret server-side and out of source control. Configure your Razorpay account to auto-capture payments. For webhook updates, set the endpoint to `https://<your-host>/canteen/payments/razorpay/webhook`, subscribe to `payment.captured` and `payment.failed`, and export the webhook signing secret as `RAZORPAY_WEBHOOK_SECRET`. Use HTTPS for deployed webhook URLs. Switch to live keys only after testing in Razorpay test mode and completing the account's activation requirements.
- The app does not handle refunds, settlements, or disputes. If payment verification is temporarily unavailable, the order remains pending and a signed webhook can still confirm a later capture. Online payments must be at least ₹1.00.
- The initial menu is empty. Canteen staff must add the actual menu and prices before students can order; no sample menu or prices are invented.

The upload folder is created automatically.

## Claim and CRT workflow
1. A student reports a found item and sets a private ownership question and answer.
2. The question is shown on the item page; the expected answer is never shown.
3. A claimant must submit the correct answer and a short explanation.
4. The student who reported the found item reviews the request and approves or rejects it.
5. An approved claim changes the item's status to `claimed`.
6. After the physical handover, the claimant (the actual owner) confirms receipt from My Claims or the item page.
7. Only the owner's confirmation marks the item `returned` and awards 30 CRT to the finder. The finder cannot mark their own report as returned.

## CRT rules
- CRT is a recognition and achievement system, not cash, coupons or a redeemable currency.
- Points are awarded only for verified found-item returns.
- The owner must pass the private ownership question, have the claim approved, and then confirm physical receipt.
- A unique database key prevents more than one CRT award for the same item; item status and row locking prevent repeat confirmations.
- Duplicate reports with the same item type, normalized item name, category, location and event date are rejected.
- Weekly rankings use verified points earned since Monday; monthly rankings use verified points earned since the first day of the month. Lifetime points and achievement levels do not reset.
- Certificate pages can be printed or saved as PDF from the browser. They are project-generated certificates; official institutional recognition requires college authorization.

## Important security notes before deployment
This is a college project starter, not a production-hardened service. Before public deployment:
- Set a strong random `SECRET_KEY`.
- Set `debug=False` and use HTTPS.
- Add CSRF protection and rate limiting.
- Validate image content (not only file extensions) and consider malware scanning.
- Add moderation/reporting and retention policies for uploaded content.
- Restrict staff/admin account creation and add role-based permissions.
- Configure transactional email for password-reset OTPs.
- Back up the MySQL database and uploaded images.

## Existing data
The app uses `CREATE TABLE IF NOT EXISTS`, so starting it adds the Lost & Found tables without dropping your existing `users` table or registered accounts.
