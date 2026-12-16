**To:** Sam, Ken
**Attachments:** A3_pm_patients_without_ehr_chart_20261203.csv (send encrypted), Oregon_confirmations_20261203.xlsx
**Subject:** Oregon - status 12/03 and Ken's items

Hi Sam, Ken,

Quick status:
- Agent on ONA0067 is running and pulling from PM, EHR and the document shares (read only).
- PM data (patients, insurance, future appointments) is built; QA 12/04 and 12/07 as planned.
- Clinical 100-patient build is done with Natalie's 12/02 rules.
- Documents 100-patient test: 1,295 copied and verified, athena index passes with no errors. RTF documents will be
  converted to searchable PDF; samples to follow.

Ken, on your items:
1. A3: attached are the PM patient IDs of the 707 patients with no EHR chart (IDs only). Please let us know which are
   merged charts.
2. B3 / ESIG: we will use your usr.homelocation query for Neurology users. How can we tell a generic or shared
   account (for example ESIG, interface, system or scanning accounts) from a real user? Is there a user type,
   flag, naming pattern or list we should use? And should documents owned by those accounts migrate when they
   belong to Neurology patients? (For reference, the sheet "B3 Document owners" lists the accounts behind the
   documents left out in our 100-patient test.)
3. C1: yes, a list of EXTREFID to file name for the Neurology_EXT files would help as a cross-check.
4. G3 / G5: please confirm in writing that our agent may stay on ONA0067 through go-live. Nothing else is needed; if
   NSCIT can set the task "Oregon Sync Agent" to "Run whether user is logged on or not", it will restart on its own
   after a reboot. Otherwise we check it after patch weekends.

Thanks,
[Your name]
