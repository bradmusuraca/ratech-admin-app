$cmd = (Get-Content "$PSScriptRoot\deploy_all_remote.txt" -Raw).Trim()
& powershell -ExecutionPolicy Bypass -File "$PSScriptRoot\sage_run.ps1" -Command $cmd
