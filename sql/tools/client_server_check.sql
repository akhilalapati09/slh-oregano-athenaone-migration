/* client_server_check.sql - run in SSMS inside the client's RDP session. Reads server facts only - NO patient data.
   Tells us whether our app can query this SQL Server directly, and whether the ETL can run here.
   Send back the results (screenshot or copy) - they contain no PHI. */
SET NOCOUNT ON;

-- 1. Which server / version / edition
SELECT @@SERVERNAME AS server_name, SERVERPROPERTY('MachineName') AS machine, SERVERPROPERTY('ProductVersion') AS version,
       SERVERPROPERTY('Edition') AS edition, SERVERPROPERTY('IsClustered') AS clustered;

-- 2. How we are connected: the IP + TCP port SQL Server listens on (port is what the client must open for us)
SELECT local_net_address AS server_ip, local_tcp_port AS server_port, net_transport, auth_scheme
  FROM sys.dm_exec_connections WHERE session_id = @@SPID;

-- 3. Who am I, and does the server allow SQL logins (needed to connect from outside without their domain)
SELECT SUSER_SNAME() AS my_login,
       CASE SERVERPROPERTY('IsIntegratedSecurityOnly') WHEN 1 THEN 'Windows logins only (SQL logins disabled)'
            ELSE 'Windows + SQL logins allowed' END AS authentication_mode;

-- 4. Databases on this server (find the PM database name)
SELECT name, state_desc, recovery_model_desc, create_date FROM sys.databases WHERE database_id > 4 ORDER BY name;

-- 5. My rights: can I create a database (ETL working DB) / am I read-only
SELECT HAS_PERMS_BY_NAME(NULL, NULL, 'CREATE ANY DATABASE') AS can_create_database,
       IS_SRVROLEMEMBER('sysadmin') AS is_sysadmin;

-- 6. Size of the PM data we read (counts only) - change the database name if it is not the current one
SELECT DB_NAME() AS current_database,
       (SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id = OBJECT_ID('dbo.PatientProfile') AND p.index_id IN (0, 1)) AS patient_rows,
       (SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id = OBJECT_ID('dbo.Appointments') AND p.index_id IN (0, 1)) AS appointment_rows,
       HAS_PERMS_BY_NAME('dbo.PatientProfile', 'OBJECT', 'SELECT') AS can_read_patients;
