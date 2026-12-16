$c = [IO.File]::ReadAllText("$PSScriptRoot\deploy_bridge_remote.ps1")
& "$PSScriptRoot\sage_run.ps1" -Command $c -TimeoutSeconds 120
