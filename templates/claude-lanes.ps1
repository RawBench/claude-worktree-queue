param(
  [Parameter(Mandatory=$true)][string]$Lane,
  [Parameter(Mandatory=$true)][string]$Prompt,
  [int]$Port = 8781
)
$env:PORT = "$Port"
$env:PULSE_DB_PATH = ".lane-state/$Lane.db"
claude -w $Lane -p $Prompt --permission-mode acceptEdits
