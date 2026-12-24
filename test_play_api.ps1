param(
    [string]$BaseUrl = 'http://192.168.15.10:8765',
    [string]$KeyPath = (Join-Path $PSScriptRoot 'test_play_api_key.txt'),
    # Anonymized mode is the default for solver/model consumption: state and
    # postState responses carry no display names, no raw client blob, no
    # timestamp, and no site-identifying data. Pass -Anonymized:$false when
    # dot-sourcing to get the full envelope (debugging, manual operations).
    [bool]$Anonymized = $true
)

$script:TestPlayBaseUrl = $BaseUrl.TrimEnd('/')
$script:TestPlayApiKey = (Get-Content -Raw -LiteralPath $KeyPath).Trim()
$script:TestPlayHeaders = @{ 'X-API-Key' = $script:TestPlayApiKey }
$script:TestPlayAnonymized = $Anonymized

function Get-TestPlayUri {
    param([string]$Path, [string]$TableId)

    $uri = "$script:TestPlayBaseUrl$Path"
    $query = @()
    if ($script:TestPlayAnonymized) {
        $query += 'anonymized=1'
    }
    if ($TableId) {
        $query += 'tableId=' + [uri]::EscapeDataString($TableId)
    }
    if ($query.Count -gt 0) {
        $uri += '?' + ($query -join '&')
    }
    return $uri
}

function Test-TestPlayConnection {
    Invoke-RestMethod -Method Get -Uri "$script:TestPlayBaseUrl/health" -TimeoutSec 10
}

function Get-TestPlayTables {
    Invoke-RestMethod -Method Get `
        -Uri (Get-TestPlayUri '/v1/tables') `
        -Headers $script:TestPlayHeaders `
        -TimeoutSec 20
}

function Get-TestPlayState {
    param([Parameter(Mandatory = $false)][string]$TableId)

    Invoke-RestMethod -Method Get `
        -Uri (Get-TestPlayUri '/v1/table/state' $TableId) `
        -Headers $script:TestPlayHeaders `
        -TimeoutSec 20
}

function Get-TestPlayTournament {
    param([Parameter(Mandatory = $false)][string]$TableId)

    Invoke-RestMethod -Method Get `
        -Uri (Get-TestPlayUri '/v1/tournament' $TableId) `
        -Headers $script:TestPlayHeaders `
        -TimeoutSec 20
}

function Send-TestPlayAction {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [ValidateSet('fold', 'check', 'call', 'bet', 'raise', 'allIn')]
        [string]$Action,

        [Parameter(Mandatory = $false)]
        [double]$Amount,

        [Parameter(Mandatory = $true)]
        [long]$ExpectedHand,

        [Parameter(Mandatory = $false)]
        [string]$TableId
    )

    $body = @{
        action = $Action
        expectedHand = $ExpectedHand
    }

    if ($PSBoundParameters.ContainsKey('Amount')) {
        $body.amount = $Amount
    }
    if ($TableId) {
        $body.tableId = $TableId
    }

    Invoke-RestMethod -Method Post `
        -Uri (Get-TestPlayUri '/v1/table/action' $TableId) `
        -Headers $script:TestPlayHeaders `
        -ContentType 'application/json' `
        -Body ($body | ConvertTo-Json -Compress) `
        -TimeoutSec 20
}

function Send-TestPlaySitOut {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [long]$ExpectedHand,

        [Parameter(Mandatory = $false)]
        [bool]$SitOut = $true,

        [Parameter(Mandatory = $false)]
        [string]$TableId
    )

    $body = @{
        action = 'sitOutNH'
        expectedHand = $ExpectedHand
        value = $SitOut
    }
    if ($TableId) {
        $body.tableId = $TableId
    }

    Invoke-RestMethod -Method Post `
        -Uri (Get-TestPlayUri '/v1/table/action' $TableId) `
        -Headers $script:TestPlayHeaders `
        -ContentType 'application/json' `
        -Body ($body | ConvertTo-Json -Compress) `
        -TimeoutSec 20
}

function Send-TestPlayRebuy {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $false)]
        [double]$Amount,

        # Tournament (MTT) rebuy units: 1 = ordinary rebuy (default), 2 = double rebuy.
        # Mutually exclusive with -Amount, which is for non-tournament play tables.
        [Parameter(Mandatory = $false)]
        [ValidateSet(1, 2)]
        [int]$Count,

        [Parameter(Mandatory = $false)]
        [long]$ExpectedHand,

        [Parameter(Mandatory = $false)]
        [string]$TableId
    )

    $body = @{}
    if ($PSBoundParameters.ContainsKey('Amount')) {
        $body.amount = $Amount
    }
    if ($PSBoundParameters.ContainsKey('Count')) {
        $body.count = $Count
    }
    if ($PSBoundParameters.ContainsKey('ExpectedHand')) {
        $body.expectedHand = $ExpectedHand
    }
    if ($TableId) {
        $body.tableId = $TableId
    }

    Invoke-RestMethod -Method Post `
        -Uri (Get-TestPlayUri '/v1/table/rebuy' $TableId) `
        -Headers $script:TestPlayHeaders `
        -ContentType 'application/json' `
        -Body ($body | ConvertTo-Json -Compress) `
        -TimeoutSec 20
}
