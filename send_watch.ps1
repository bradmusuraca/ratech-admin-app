$cmd = (Get-Content "$PSScriptRoot\watch_remote_cmd.txt" -Raw).Trim()
& powershell -ExecutionPolicy Bypass -File "$PSScriptRoot\sage_run.ps1" -Command $cmd
