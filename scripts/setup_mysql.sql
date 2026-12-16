-- Filing Analyst MySQL 8.4 LTS setup script (native Windows, no Docker).
-- Prerequisites:
--   1. MySQL 8.4 LTS installed and running on 127.0.0.1:3306.
--   2. Verify server version before running: SELECT VERSION();  (must be 8.4.x)
--   3. Replace 'CHANGE_ME_REPLACE_BEFORE_RUNNING' below with a strong password,
--      and put the matching DSN in your local .env (never commit passwords):
--      FA_DATABASE_URL=mysql+pymysql://fa:<URL_ENCODED_PASSWORD>@127.0.0.1:3306/fa?charset=utf8mb4

CREATE DATABASE IF NOT EXISTS `fa`
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_0900_ai_ci;

-- Create both 'localhost' and '127.0.0.1' accounts with caching_sha2_password
-- (MySQL 8.4 default; do not enable mysql_native_password).
CREATE USER IF NOT EXISTS 'fa'@'localhost'
  IDENTIFIED WITH caching_sha2_password BY 'CHANGE_ME_REPLACE_BEFORE_RUNNING';

CREATE USER IF NOT EXISTS 'fa'@'127.0.0.1'
  IDENTIFIED WITH caching_sha2_password BY 'CHANGE_ME_REPLACE_BEFORE_RUNNING';

-- Least-privilege grants restricted to the `fa` schema only.
GRANT ALL PRIVILEGES ON `fa`.* TO 'fa'@'localhost';
GRANT ALL PRIVILEGES ON `fa`.* TO 'fa'@'127.0.0.1';

FLUSH PRIVILEGES;
