@echo off
rem Oregon query console: edit queries, build + publish signed packs, run reports on the agent, see the CSVs.
rem Uses the AWS profile shown at the top of the window (default slh-oregano-agent).
cd /d "%~dp0"
start "" pyw -m oregon_sync.tools.query_console
