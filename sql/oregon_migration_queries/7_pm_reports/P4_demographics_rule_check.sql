-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts only - no patient data. Each statement is one report: P4A, P4B (the file name prefix + A, B).
-- P4 (Sam / ONA lead 12/11): proves the new demographics rules of PM_E01_demographicsmatch.sql on LIVE PM before the file is
-- run, with the same population (not obsolete, last + first name + DOB, registered on or before the 11/30/2026 cutoff):
--   phones rule A (athena Mobile = PM home, else cell, else other; athena Home = PM cell, else another non-work number),
--   Notes from PatientProfile.AlertNotes (was ProfileNotes), Preferred Name dropped when equal to the first name,
--   contact preference following the number.
-- The phone block is a copy of PM_E01's (keep the two in step).
-- P4A: one row per measure with its patient count.
WITH pop AS (
  SELECT pp.Created,
         ph.home, ph.work, ph.mobile, ph.other,
         CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other)
              WHEN ph.mobile IS NOT NULL THEN ph.other END AS new_home,
         COALESCE(ph.home, ph.mobile, ph.other) AS new_mobile,
         CASE WHEN NULLIF(LTRIM(RTRIM(CAST(pp.AlertNotes AS varchar(max)))), '') IS NOT NULL THEN 1 ELSE 0 END AS has_alert,
         CASE WHEN NULLIF(LTRIM(RTRIM(CAST(pp.ProfileNotes AS varchar(max)))), '') IS NOT NULL THEN 1 ELSE 0 END AS has_profile,
         CASE WHEN NULLIF(LTRIM(RTRIM(pp.Nickname)), '') IS NULL THEN 'none'
              WHEN UPPER(LTRIM(RTRIM(pp.Nickname))) = UPPER(LTRIM(RTRIM(pp.First))) THEN 'same'
              ELSE 'kept' END AS nick
    FROM dbo.PatientProfile pp
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
    OUTER APPLY (
      SELECT MAX(CASE WHEN o.k = 'home' AND o.rk = 1 THEN o.d END) AS home,
             MAX(CASE WHEN o.k = 'work' AND o.rk = 1 THEN o.d END) AS work,
             MAX(CASE WHEN o.k = 'mobile' AND o.rk = 1 THEN o.d END) AS mobile,
             MAX(CASE WHEN o.oth = 1 AND o.ro = 1 THEN o.d END) AS other
        FROM (SELECT z.*, ROW_NUMBER() OVER (PARTITION BY z.oth ORDER BY z.n) AS ro
                FROM (SELECT y.*, CASE WHEN y.d IS NOT NULL AND (y.k IS NULL OR (y.k = 'home' AND y.rk > 1)) THEN 1 ELSE 0 END
                                    AS oth
                        FROM (SELECT v.n, k.k, c.d,
                                     ROW_NUMBER() OVER (PARTITION BY k.k ORDER BY CASE WHEN c.d IS NULL THEN 1 ELSE 0 END, v.n)
                                       AS rk
                                FROM (VALUES (1, pp.Phone1, pp.Phone1Type), (2, pp.Phone2, pp.Phone2Type),
                                             (3, pp.Phone3, pp.Phone3Type)) v(n, p, t)
                               CROSS APPLY (SELECT CASE WHEN v.t LIKE 'Home%' THEN 'home'
                                                        WHEN v.t LIKE 'Work%' OR v.t LIKE 'Business%' OR v.t LIKE 'Office%'
                                                          THEN 'work'
                                                        WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN 'mobile'
                                                        WHEN ISNULL(v.t, '') LIKE 'Fax%' THEN 'fax' END AS k) k
                               CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''),
                                                   '-', ''), ' ', ''), '.', ''), '+', '') AS r) a
                               CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10)
                                                        ELSE a.r END AS r) b
                               CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c
                             ) y) z) o) ph
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
     AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL
     AND pp.Created < '2026-12-01')
SELECT m.measure, SUM(m.hit) AS patients
  FROM pop
 CROSS APPLY (VALUES
   ('01 patients in the file (cutoff 11/30/2026)', 1),
   ('02 registered 11/16/2026 - 11/30/2026 (not in the 11/15 backup)', CASE WHEN pop.Created >= '2026-11-16' THEN 1 ELSE 0 END),
   ('03 PM home number', CASE WHEN pop.home IS NOT NULL THEN 1 ELSE 0 END),
   ('04 PM cell number', CASE WHEN pop.mobile IS NOT NULL THEN 1 ELSE 0 END),
   ('05 PM work number', CASE WHEN pop.work IS NOT NULL THEN 1 ELSE 0 END),
   ('06 PM other number (untyped / message / second home)', CASE WHEN pop.other IS NOT NULL THEN 1 ELSE 0 END),
   ('07 athena Mobile filled (rule A)', CASE WHEN pop.new_mobile IS NOT NULL THEN 1 ELSE 0 END),
   ('08 athena Home filled (rule A)', CASE WHEN pop.new_home IS NOT NULL THEN 1 ELSE 0 END),
   ('09 athena Work filled', CASE WHEN pop.work IS NOT NULL THEN 1 ELSE 0 END),
   ('10 no phone at all', CASE WHEN pop.new_mobile IS NULL AND pop.work IS NULL THEN 1 ELSE 0 END),
   ('11 Patient Alert Notes filled (new Notes source)', pop.has_alert),
   ('12 Patient Notes filled (old Notes source, no longer sent)', pop.has_profile),
   ('13 both notes boxes filled', CASE WHEN pop.has_alert = 1 AND pop.has_profile = 1 THEN 1 ELSE 0 END),
   ('14 Preferred Name sent (differs from first name)', CASE WHEN pop.nick = 'kept' THEN 1 ELSE 0 END),
   ('15 Preferred Name dropped (same as first name)', CASE WHEN pop.nick = 'same' THEN 1 ELSE 0 END)) m(measure, hit)
 GROUP BY m.measure
 ORDER BY m.measure;
-- P4B: contact preference, PM value -> athena value before (run 18 rule) and now (preference follows the number), with counts.
SELECT ISNULL(cb.Description, '(blank)') AS pm_contact_by,
       CASE WHEN cb.Description LIKE '%Portal%' THEN 'Portal'
            WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%' THEN 'Mobile Phone'
            WHEN cb.Description LIKE '%Work%' THEN 'Work Phone'
            WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone' THEN 'Home Phone'
            WHEN cb.Description LIKE '%Mail%' AND cb.Description NOT LIKE '%E%mail%' THEN 'Mail' END AS athena_before,
       CASE WHEN cb.Description LIKE '%Portal%' THEN 'Portal'
            WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%'
              THEN CASE WHEN hm.has_home = 1 AND hm.has_cell = 1 THEN 'Home Phone' ELSE 'Mobile Phone' END
            WHEN cb.Description LIKE '%Work%' THEN 'Work Phone'
            WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone' THEN 'Mobile Phone'
            WHEN cb.Description LIKE '%Mail%' AND cb.Description NOT LIKE '%E%mail%' THEN 'Mail' END AS athena_now,
       COUNT(*) AS patients
  FROM dbo.PatientProfile pp
  LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
  LEFT JOIN dbo.MedLists cb ON cb.MedListsId = pp.ContactByMId
 CROSS APPLY (SELECT MAX(CASE WHEN v.t LIKE 'Home%' AND LEN(c.d) > 0 THEN 1 ELSE 0 END) AS has_home,
                     MAX(CASE WHEN (v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%') AND LEN(c.d) > 0 THEN 1 ELSE 0 END) AS has_cell
                FROM (VALUES (pp.Phone1, pp.Phone1Type), (pp.Phone2, pp.Phone2Type), (pp.Phone3, pp.Phone3Type)) v(p, t)
               CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                   ' ', ''), '.', ''), '+', '') AS r) a
               CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10) ELSE a.r END AS r) b
               CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) hm
 WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
   AND ISNULL(pp.pstatus, 'A') <> 'O'
   AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
   AND pp.Birthdate IS NOT NULL
   AND pp.Created < '2026-12-01'
 GROUP BY cb.Description,
       CASE WHEN cb.Description LIKE '%Portal%' THEN 'Portal'
            WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%' THEN 'Mobile Phone'
            WHEN cb.Description LIKE '%Work%' THEN 'Work Phone'
            WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone' THEN 'Home Phone'
            WHEN cb.Description LIKE '%Mail%' AND cb.Description NOT LIKE '%E%mail%' THEN 'Mail' END,
       CASE WHEN cb.Description LIKE '%Portal%' THEN 'Portal'
            WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%'
              THEN CASE WHEN hm.has_home = 1 AND hm.has_cell = 1 THEN 'Home Phone' ELSE 'Mobile Phone' END
            WHEN cb.Description LIKE '%Work%' THEN 'Work Phone'
            WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone' THEN 'Mobile Phone'
            WHEN cb.Description LIKE '%Mail%' AND cb.Description NOT LIKE '%E%mail%' THEN 'Mail' END
 ORDER BY patients DESC;
