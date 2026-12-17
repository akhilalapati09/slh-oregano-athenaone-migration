-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Schema metadata only - no patient data (column names and types of three athenaFlow tables).
-- Q31 (Stage 3 encounter PDF, user 12/14). The encounter PDF must show what the athenaFlow print shows: the patient's
--     home phone from the EHR patient record (ML.PERSON - its phone columns are not in our queries yet), the
--     "Electronically Signed by" lines (ML.DOCCONTB) and the provider's full name (ML.USR). Confirms the real column
--     names before the note-text command reads them. Light.
SELECT /*csv*/ c.TABLE_NAME, c.COLUMN_ID, c.COLUMN_NAME, c.DATA_TYPE, c.DATA_LENGTH, c.NULLABLE
  FROM ALL_TAB_COLUMNS c
 WHERE c.OWNER = 'ML' AND c.TABLE_NAME IN ('PERSON', 'USR', 'DOCCONTB')
 ORDER BY c.TABLE_NAME, c.COLUMN_ID;
