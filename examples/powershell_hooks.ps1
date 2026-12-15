# PowerShell helpers for hooking an agent or build script into the light.
#
# Dot-source it, then:
#
#   Set-AgentLight busy
#   ... work ...
#   Set-AgentLight done
#
# or wrap a block:
#
#   Invoke-WithLight -Source build { .\build.ps1 }
#
# Requires notifierd to be running (the DSH plugin starts it automatically, or
# run `python daemon\notifierd.py`).

function Set-AgentLight {
    param(
        [Parameter(Mandatory)]
        [ValidateSet('idle', 'busy', 'done', 'ask', 'auth', 'error', 'off')]
        [string]$State,
        [string]$Source = 'pwsh',
        [string]$Agent = 'pwsh',
        [int]$Count = 0,
        [int]$HoldMs = 0,
        [int]$Port = 7521
    )

    $payload = @{
        op      = 'state'
        state   = $State
        source  = $Source
        agent   = $Agent
        count   = $Count
        persist = $true          # one-shot process: do not bind to the socket
    }
    if ($HoldMs -gt 0) { $payload.hold_ms = $HoldMs }

    $json = $payload | ConvertTo-Json -Compress
    try {
        $client = [System.Net.Sockets.TcpClient]::new('127.0.0.1', $Port)
        try {
            $writer = [System.IO.StreamWriter]::new(
                $client.GetStream(),
                [System.Text.UTF8Encoding]::new($false)
            )
            $writer.AutoFlush = $true
            $writer.WriteLine($json)
        } finally {
            $client.Close()
        }
    } catch {
        # The light must never break the work it is reporting on.
        Write-Warning "agent light unavailable: $($_.Exception.Message)"
    }
}

function Set-AgentLightTheme {
    param(
        [Parameter(Mandatory)][string]$Agent,
        [Parameter(Mandatory)][string]$Color,
        [int]$Port = 7521
    )
    $payload = @{ op = 'theme'; agent = $Agent; color = $Color } | ConvertTo-Json -Compress
    try {
        $client = [System.Net.Sockets.TcpClient]::new('127.0.0.1', $Port)
        try {
            $writer = [System.IO.StreamWriter]::new(
                $client.GetStream(),
                [System.Text.UTF8Encoding]::new($false)
            )
            $writer.AutoFlush = $true
            $writer.WriteLine($payload)
        } finally {
            $client.Close()
        }
    } catch {
        Write-Warning "agent light unavailable: $($_.Exception.Message)"
    }
}

function Invoke-WithLight {
    param(
        [Parameter(Mandatory)][scriptblock]$Action,
        [string]$Source = 'pwsh'
    )

    Set-AgentLight -State busy -Source $Source
    try {
        & $Action
        Set-AgentLight -State done -Source $Source
    } catch {
        Set-AgentLight -State error -Source $Source
        throw
    }
}

# --- demo -------------------------------------------------------------------
if ($MyInvocation.InvocationName -ne '.') {
    Write-Host 'demo: theme #00FF88, busy 3 s -> done'
    Set-AgentLightTheme -Agent pwsh -Color '#00FF88'
    Set-AgentLight -State busy
    Start-Sleep -Seconds 3
    Set-AgentLight -State done
}
