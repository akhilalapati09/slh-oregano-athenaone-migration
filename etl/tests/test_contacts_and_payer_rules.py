"""P8/P9 (live PM, 12/11): PM never sets PatientRelationship.IsGuardian / IsEmergencyContact; Type 5 holds the personal
contacts (Types 2/3/4 are provider links). InsuranceCarriers.ECSPayorId is blank everywhere; the payer id is in PayorTable.
Text checks only - no database.   python -m pytest etl/tests/test_contacts_and_payer_rules.py -q"""
from __future__ import annotations

import re
from pathlib import Path

ETL = Path(__file__).resolve().parent.parent
ROOT = ETL.parent
E01 = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E01_demographicsmatch.sql"
E02 = ROOT / "sql" / "oregon_migration_queries" / "1_pm_extract" / "PM_E02_patientinsurance.sql"


def flat(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


def test_pm_extract_emergency_contact_is_the_first_type5_contact_not_only_flagged_ones():
    text = flat(E01)
    assert "AND r.Type = 5 AND r.IsEmergencyContact = 'Y'" not in text
    assert ("WHERE r.PatientProfileId = pp.PatientProfileId AND r.Type = 5 AND ISNULL(r.IsEmergencyContact, '') <> 'N' "
            "AND ISNULL(ecl.Description, '') <> 'Patient' "
            "AND NULLIF(LTRIM(RTRIM(CONCAT(pc.First, pc.Last))), '') IS NOT NULL") in text
    assert "ORDER BY CASE WHEN r.IsEmergencyContact = 'Y' THEN 0 ELSE 1 END, r.ListOrder, r.PatientRelationshipId DESC) ec" in text


def test_pm_extract_guardian_is_flagged_labelled_or_a_parent_of_a_minor():
    text = flat(E01)
    assert ("AND (r.IsGuardian = 'Y' OR gdl.Description LIKE '%Guardian%' OR (pp.Birthdate > DATEADD(year, -18, @CutoffDate) "
            "AND (gdl.Description LIKE '%Parent%' OR gdl.Description LIKE '%Mother%' OR gdl.Description LIKE '%Father%'))) "
            "AND ISNULL(r.IsGuardian, '') <> 'N'") in text


def test_etl_contacts_follow_the_same_rule():
    text = flat(ETL / "sql" / "30_xform_patient.sql")
    assert "WHERE pc.is_emergency_contact = 'Y'" not in text and "WHERE pc.is_guardian = 'Y'" not in text
    assert ("ISNULL(pc.is_emergency_contact, '') <> 'N' AND ISNULL(pc.relationship_desc, '') <> 'Patient' "
            "AND NULLIF(LTRIM(RTRIM(CONCAT(pc.first_name, pc.last_name))), '') IS NOT NULL") in text
    assert ("(pc.is_guardian = 'Y' OR pc.relationship_desc LIKE '%Guardian%' OR (sp.birthdate > DATEADD(year, -18, '2026-11-30') "
            "AND (pc.relationship_desc LIKE '%Parent%' OR pc.relationship_desc LIKE '%Mother%' "
            "OR pc.relationship_desc LIKE '%Father%'))) AND ISNULL(pc.is_guardian, '') <> 'N'") in text
    assert "ORDER BY c.flagged DESC, c.list_order, c.relationship_id DESC" in text


def test_pm_extract_payer_id_falls_back_to_the_payor_table():
    text = flat(E02)
    assert ("COALESCE(NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), ''), py.Payor, NULLIF(LTRIM(RTRIM(ic.OtherPayerIdNumber)), ''))"
            in text)
    assert ("OUTER APPLY (SELECT TOP 1 NULLIF(LTRIM(RTRIM(pt.Payor)), '') AS Payor FROM dbo.PayorTable pt "
            "WHERE pt.InsuranceCarriersId = ic.InsuranceCarriersId AND NULLIF(LTRIM(RTRIM(pt.Payor)), '') IS NOT NULL "
            "ORDER BY pt.PayorTableId) py") in text
