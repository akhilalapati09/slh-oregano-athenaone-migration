/* 05_rules - every transformation rule, defined once and used by all three files (see etl/RULES.md).
   Scalar functions are simple expressions so SQL Server 2022 inlines them (no per-row call overhead). */

-- R-TEXT: line breaks / tabs -> spaces (a break inside any value would split the record in the delimited file),
--         trim, cut to the athena length, empty -> NULL (exported as blank)
CREATE OR ALTER FUNCTION xform.fn_text(@s nvarchar(max), @len int) RETURNS nvarchar(4000) AS
BEGIN RETURN NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(@s, CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), @len), N'') END;
GO
-- R-NOTES: line breaks / tabs -> spaces (keeps the delimited file intact), trim, cut
CREATE OR ALTER FUNCTION xform.fn_notes(@s nvarchar(max), @len int) RETURNS nvarchar(4000) AS
BEGIN RETURN NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(@s, CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), @len), N'') END;
GO
-- R-DATE: MM/DD/YYYY
CREATE OR ALTER FUNCTION xform.fn_mdy(@d datetime) RETURNS varchar(10) AS
BEGIN RETURN CONVERT(varchar(10), @d, 101) END;
GO
-- R-PHONE: strip ( ) - . + space, drop a leading 1 on 11 digits, keep only 7 or 10 digits
CREATE OR ALTER FUNCTION xform.fn_phone(@p varchar(100)) RETURNS varchar(10) AS
BEGIN
  DECLARE @r varchar(100) = REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(@p, '(', ''), ')', ''), '-', ''), ' ', ''), '.', ''), '+', '');
  IF LEN(@r) = 11 AND LEFT(@r, 1) = '1' SET @r = SUBSTRING(@r, 2, 10);
  RETURN CASE WHEN LEN(@r) IN (7, 10) AND @r NOT LIKE '%[^0-9]%' THEN @r END;
END;
GO
-- R-PHONE-TYPE: PM phone type text -> home | work | mobile | NULL
CREATE OR ALTER FUNCTION xform.fn_phone_kind(@t varchar(100)) RETURNS varchar(10) AS
BEGIN
  RETURN CASE WHEN @t LIKE 'Home%' THEN 'home'
              WHEN @t LIKE 'Work%' OR @t LIKE 'Business%' OR @t LIKE 'Office%' THEN 'work'
              WHEN @t LIKE 'Cell%' OR @t LIKE 'Mobile%' THEN 'mobile'
              WHEN ISNULL(@t, '') LIKE 'Fax%' THEN 'fax' END;
END;
GO
-- R-SSN: digits only, exactly 9, placeholders blanked
CREATE OR ALTER FUNCTION xform.fn_ssn(@s varchar(50)) RETURNS varchar(9) AS
BEGIN
  DECLARE @d varchar(50) = REPLACE(REPLACE(@s, '-', ''), ' ', '');
  RETURN CASE WHEN LEN(@d) = 9 AND @d NOT LIKE '%[^0-9]%' AND @d NOT IN ('000000000', '999999999', '123456789') THEN @d END;
END;
GO
-- R-STATE: 2-letter code, upper-cased, else blank (one rule for all files - fixes the old State inconsistency)
CREATE OR ALTER FUNCTION xform.fn_state(@s varchar(50)) RETURNS varchar(2) AS
BEGIN RETURN CASE WHEN LEN(LTRIM(RTRIM(@s))) = 2 THEN UPPER(LTRIM(RTRIM(@s))) END END;
GO
-- R-ZIP: dashes, spaces, tabs and line breaks removed, max 10 (one rule for all files)
CREATE OR ALTER FUNCTION xform.fn_zip(@z varchar(50)) RETURNS varchar(10) AS
BEGIN
  RETURN NULLIF(LEFT(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(@z, '-', ''), ' ', ''), CHAR(9), ''), CHAR(13), ''), CHAR(10), ''), 10), '');
END;
GO
-- R-SEX: M / F / U only
CREATE OR ALTER FUNCTION xform.fn_sex(@s varchar(10)) RETURNS varchar(1) AS
BEGIN RETURN CASE WHEN @s IN ('M', 'F', 'U') THEN @s END END;
GO
