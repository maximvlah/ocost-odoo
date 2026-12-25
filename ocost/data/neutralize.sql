-- a copy never goes on as the original: its key goes, and it says so
UPDATE ocost_connection
   SET state = 'copy',
       token = NULL,
       device_code = NULL,
       cursor = NULL
 WHERE state IN ('on', 'choosing', 'asking', 'revoked');
TRUNCATE ocost_outbox;
