CREATE DATABASE IF NOT EXISTS campus_connect;
USE campus_connect;

-- The application creates and updates users, email_otps, Lost & Found,
-- teammate project/application, canteen menu/order, and CRT tables when app.py starts.
-- Canteen order tables are migrated to include Razorpay gateway IDs when app.py starts.

-- CRT (Campus Reward Tokens) tables and the lost_found_items report_fingerprint
-- migration are created automatically by app.py init_db().
-- Existing users and Lost & Found records are preserved. This schema file
-- remains a bootstrap file; running app.py creates all module tables.
