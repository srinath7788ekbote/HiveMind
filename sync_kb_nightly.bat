@echo off
REM %~dp0 = this script's directory (repo root) - survives a machine
REM rebuild under a different user profile or drive.
cd /d %~dp0

REM Trim sync_log.txt to last 5 days of entries
powershell -NoProfile -Command "$f='memory\sync_log.txt'; if(Test-Path $f){$cutoff=(Get-Date).AddDays(-5); $lines=Get-Content $f; $keep=@(); $include=$false; foreach($l in $lines){if($l -match '^\[(\d{2}-\d{2}-\d{4})'){try{$d=[datetime]::ParseExact($Matches[1],'dd-MM-yyyy',$null); $include=$d -ge $cutoff}catch{}}; if($include){$keep+=$l}}; $keep | Set-Content $f}"

echo [%date% %time%] Starting HiveMind nightly sync >> memory\sync_log.txt 2>&1
REM GitHub account switching is config-driven per client: sync_kb.py reads
REM github_account from each clients/<name>/repos.yaml and calls gh auth switch
REM itself, so no account is hardcoded here (and multi-client syncs work).
echo [%date% %time%] Rotating branches (all clients, per-client rotate_keep)... >> memory\sync_log.txt 2>&1
.venv\Scripts\python.exe scripts\rotate_branches.py --all-clients --cleanup >> memory\sync_log.txt 2>&1
.venv\Scripts\python.exe scripts\sync_kb.py --fetch --workers 4 --auto-yes >> memory\sync_log.txt 2>&1
.venv\Scripts\python.exe scripts\hti_index_all.py --workers 4 >> memory\sync_log.txt 2>&1
echo [%date% %time%] Running memory GC (orphans, stale branches, VACUUM)... >> memory\sync_log.txt 2>&1
.venv\Scripts\python.exe scripts\gc_memory.py --apply >> memory\sync_log.txt 2>&1
echo [%date% %time%] Sync complete >> memory\sync_log.txt 2>&1
