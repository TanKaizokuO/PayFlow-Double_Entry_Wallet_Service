-- Dev passwords only. Runs once, when the Postgres volume is created.
CREATE ROLE payflow_migrator LOGIN PASSWORD 'payflow_migrator';
CREATE ROLE payflow_app LOGIN PASSWORD 'payflow_app';

CREATE DATABASE payflow OWNER payflow_migrator;
CREATE DATABASE payflow_test OWNER payflow_migrator;

GRANT CONNECT ON DATABASE payflow TO payflow_app;
GRANT CONNECT ON DATABASE payflow_test TO payflow_app;
