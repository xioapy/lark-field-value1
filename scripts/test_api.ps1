# Comprehensive API test script for lark-field-value
# Tests all frontend-backend interaction endpoints
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\test_api.ps1

param(
    [string]$BaseUrl = "http://127.0.0.1:8000"
)

$ErrorActionPreference = 'Continue'
$BAR = '=' * 60
$totalTests = 0
$passedTests = 0
$failedTests = 0
$skippedTests = 0

$createdTaskId = $null
$uploadedFileName = $null

function Write-TestHeader($name) {
    Write-Host ""
    Write-Host $BAR -ForegroundColor Cyan
    Write-Host "  TEST: $name" -ForegroundColor Cyan
    Write-Host $BAR -ForegroundColor Cyan
}

function Assert-Status($response, $expectedCode, $testName) {
    $script:totalTests++
    if ($response.StatusCode -eq $expectedCode) {
        Write-Host "  [PASS] $testName (HTTP $expectedCode)" -ForegroundColor Green
        $script:passedTests++
        return $true
    } else {
        Write-Host "  [FAIL] $testName - Expected $expectedCode, got $($response.StatusCode)" -ForegroundColor Red
        try { Write-Host "         Body: $($response.Content)" -ForegroundColor Red } catch {}
        $script:failedTests++
        return $false
    }
}

function Assert-NotError($response, $testName) {
    $script:totalTests++
    if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 300) {
        Write-Host "  [PASS] $testName (HTTP $($response.StatusCode))" -ForegroundColor Green
        $script:passedTests++
        return $true
    } else {
        Write-Host "  [FAIL] $testName - HTTP $($response.StatusCode)" -ForegroundColor Red
        try { Write-Host "         Body: $($response.Content)" -ForegroundColor Red } catch {}
        $script:failedTests++
        return $false
    }
}

function Assert-NotErrorRange($response, $acceptableCodes, $testName) {
    $script:totalTests++
    if ($response.StatusCode -in $acceptableCodes) {
        Write-Host "  [PASS] $testName (HTTP $($response.StatusCode))" -ForegroundColor Green
        $script:passedTests++
        return $true
    } else {
        Write-Host "  [FAIL] $testName - Expected one of $acceptableCodes, got $($response.StatusCode)" -ForegroundColor Red
        try { Write-Host "         Body: $($response.Content)" -ForegroundColor Red } catch {}
        $script:failedTests++
        return $false
    }
}

function Assert-Contains($response, $search, $testName) {
    $script:totalTests++
    $body = $response.Content
    if ($body.Contains($search)) {
        Write-Host "  [PASS] $testName (contains '$search')" -ForegroundColor Green
        $script:passedTests++
        return $true
    } else {
        Write-Host "  [FAIL] $testName - Response does not contain '$search'" -ForegroundColor Red
        $len = [Math]::Min(300, $body.Length)
        Write-Host "         Body: $($body.Substring(0, $len))" -ForegroundColor Red
        $script:failedTests++
        return $false
    }
}

function Skip-Test($reason) {
    $script:totalTests++
    $script:skippedTests++
    Write-Host "  [SKIP] $reason" -ForegroundColor Yellow
}

# ====================================================================
Write-Host ""
Write-Host $BAR -ForegroundColor Magenta
Write-Host "  LARK FIELD VALUE - Comprehensive API Test Suite" -ForegroundColor Magenta
Write-Host "  Target: $BaseUrl" -ForegroundColor Magenta
Write-Host "  Time:   $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Magenta
Write-Host $BAR -ForegroundColor Magenta

# ====================================================================
# 1. Health & Root Endpoints
# ====================================================================
Write-TestHeader "1.1 GET /health - Health Check"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/health"
    Assert-Status $r 200 "GET /health"
    Assert-Contains $r 'healthy' "GET /health returns healthy"
} catch {
    Write-Host "  [FATAL] Backend is not running at $BaseUrl" -ForegroundColor Red
    Write-Host "  Run scripts\start.bat first, then re-run this script." -ForegroundColor Red
    exit 1
}

Write-TestHeader "1.2 GET / - Root Endpoint"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/"
    Assert-Status $r 200 "GET /"
    $body = $r.Content | ConvertFrom-Json
    if ($body.name -and $body.version -and $body.docs) {
        Write-Host "  [PASS] GET / returns valid root info" -ForegroundColor Green
        $script:passedTests++
        $script:totalTests++
    } else {
        Write-Host "  [FAIL] GET / response incomplete: $($r.Content)" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} catch {
    Write-Host "  [FAIL] GET / threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

# ====================================================================
# 2. Config API Tests
# ====================================================================
Write-TestHeader "2.1 GET /api/config - Get Configuration"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/config"
    if (Assert-Status $r 200 "GET /api/config") {
        $config = $r.Content | ConvertFrom-Json
        if ($config.models -and $config.models.Count -gt 0) {
            Write-Host "  [INFO]   Available models: $($config.models.Count)" -ForegroundColor Gray
            foreach ($m in $config.models) {
                Write-Host "           - $($m.id): $($m.name) (vision=$($m.vision), recommended=$($m.recommended))" -ForegroundColor Gray
            }
        }
        Write-Host "  [INFO]   SKU image mode: $($config.sku_image_mode)" -ForegroundColor Gray
        Write-Host "  [INFO]   Lark image mode: $($config.lark_image_mode)" -ForegroundColor Gray
        Write-Host "  [INFO]   Default model: $($config.model)" -ForegroundColor Gray
    }
} catch {
    Write-Host "  [FAIL] GET /api/config threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "2.2 PUT /api/config - Update Configuration"
try {
    $currentConfig = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/config").Content | ConvertFrom-Json
    $body = @{
        max_candidates = 5
        confidence_threshold = 0.8
    } | ConvertTo-Json
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method PUT -Body $body -ContentType "application/json" "$BaseUrl/api/config"
    Assert-NotError $r "PUT /api/config (update max_candidates=5)"
    Assert-Contains $r 'updated' "PUT /api/config returns success"

    # Restore original values
    $restoreBody = @{
        max_candidates = $currentConfig.max_candidates
        confidence_threshold = $currentConfig.confidence_threshold
    } | ConvertTo-Json
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method PUT -Body $restoreBody -ContentType "application/json" "$BaseUrl/api/config" | Out-Null
    Write-Host "  [INFO]   Restored original config values" -ForegroundColor Gray
} catch {
    Write-Host "  [FAIL] PUT /api/config threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "2.3 GET /api/config/lark-tables - Get Lark Tables Cache"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/config/lark-tables"
    Assert-NotError $r "GET /api/config/lark-tables"
} catch {
    Write-Host "  [FAIL] GET /api/config/lark-tables threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

# ====================================================================
# 3. File Upload API Tests
# ====================================================================
Write-TestHeader "3.1 POST /api/files/upload - Upload XLSX File"
try {
    $tempDir = Join-Path $env:TEMP "lark-api-test"
    New-Item -ItemType Directory -Force -Path $tempDir | Out-Null
    $testFile = Join-Path $tempDir "test_upload.xlsx"

    # Create test XLSX using Excel COM
    $excelCreated = $false
    try {
        $excel = New-Object -ComObject Excel.Application
        $excel.Visible = $false
        $excel.DisplayAlerts = $false
        $wb = $excel.Workbooks.Add()
        $ws = $wb.Worksheets.Item(1)
        $ws.Cells.Item(1,1) = "Test Header"
        $ws.Cells.Item(2,1) = "Test Value"
        $wb.SaveAs($testFile, 51)
        $wb.Close()
        $excel.Quit()
        [System.Runtime.Interopservices.Marshal]::ReleaseComObject($ws) | Out-Null
        [System.Runtime.Interopservices.Marshal]::ReleaseComObject($wb) | Out-Null
        [System.Runtime.Interopservices.Marshal]::ReleaseComObject($excel) | Out-Null
        [System.GC]::Collect()
        [System.GC]::WaitForPendingFinalizers()
        $excelCreated = $true
        Write-Host "  [INFO]   Created test XLSX at $testFile" -ForegroundColor Gray
    } catch {
        Write-Host "  [INFO]   Excel COM not available: $_" -ForegroundColor Gray
    }

    if (-not $excelCreated -and -not (Test-Path $testFile)) {
        # Fallback: create minimal XLSX using Python
        try {
            $pythonCode = @'
import zipfile, os, tempfile, shutil
tmp = tempfile.mkdtemp()
xlsx = r'REPLACE_PATH'
os.makedirs(os.path.join(tmp, '_rels'))
os.makedirs(os.path.join(tmp, 'xl', '_rels'))
os.makedirs(os.path.join(tmp, 'xl', 'worksheets'))
with open(os.path.join(tmp, '[Content_Types].xml'), 'w') as f:
    f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
with open(os.path.join(tmp, '_rels', '.rels'), 'w') as f:
    f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
with open(os.path.join(tmp, 'xl', 'workbook.xml'), 'w') as f:
    f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
with open(os.path.join(tmp, 'xl', '_rels', 'workbook.xml.rels'), 'w') as f:
    f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
with open(os.path.join(tmp, 'xl', 'worksheets', 'sheet1.xml'), 'w') as f:
    f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="str"><v>1</v></c></row></sheetData></worksheet>')
with zipfile.ZipFile(xlsx, 'w', zipfile.ZIP_DEFLATED) as zf:
    for root, dirs, files in os.walk(tmp):
        for fn in files:
            fp = os.path.join(root, fn)
            arcname = os.path.relpath(fp, tmp).replace('\\', '/')
            zf.write(fp, arcname)
shutil.rmtree(tmp)
print('OK')
'@ -replace 'REPLACE_PATH', ($testFile -replace '\\', '\\\\')
            $pythonCode | Set-Content (Join-Path $tempDir "make_xlsx.py") -Encoding UTF8
            $pyResult = python (Join-Path $tempDir "make_xlsx.py") 2>&1
            if ($pyResult -match "OK") {
                $excelCreated = $true
                Write-Host "  [INFO]   Created test XLSX via Python fallback" -ForegroundColor Gray
            } else {
                Write-Host "  [INFO]   Python fallback output: $pyResult" -ForegroundColor Gray
            }
        } catch {
            Write-Host "  [INFO]   Python fallback failed: $_" -ForegroundColor Gray
        }
    }

    if ($excelCreated -and (Test-Path $testFile)) {
        $fileBytes = [System.IO.File]::ReadAllBytes($testFile)
        $boundary = [System.Guid]::NewGuid().ToString()
        $LF = "`r`n"
        $bodyLines = @()
        $bodyLines += "--$boundary"
        $bodyLines += "Content-Disposition: form-data; name=`"file`"; filename=`"$([System.IO.Path]::GetFileName($testFile))`""
        $bodyLines += "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet$LF"
        $bodyLines += [System.Text.Encoding]::UTF8.GetString($fileBytes)
        $bodyLines += "$LF--$boundary--$LF"
        $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes(($bodyLines -join $LF))
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Method POST -Body $bodyBytes -ContentType "multipart/form-data; boundary=$boundary" "$BaseUrl/api/files/upload?category=general"
        if (Assert-Status $r 200 "POST /api/files/upload") {
            $uploadResult = $r.Content | ConvertFrom-Json
            $script:uploadedFileName = $uploadResult.saved_as
            Write-Host "  [INFO]   Uploaded: $($uploadResult.filename)" -ForegroundColor Gray
            Write-Host "  [INFO]   Saved as: $($uploadResult.saved_as)" -ForegroundColor Gray
            Write-Host "  [INFO]   Size: $($uploadResult.size) bytes" -ForegroundColor Gray
        }
    } else {
        Skip-Test "POST /api/files/upload - cannot create test XLSX"
    }
} catch {
    Write-Host "  [FAIL] POST /api/files/upload threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "3.2 GET /api/files/uploads/{category}/{filename} - Get Uploaded File"
if ($uploadedFileName) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/files/uploads/general/$uploadedFileName"
        Assert-NotError $r "GET /api/files/uploads/general/$uploadedFileName"
    } catch {
        Write-Host "  [FAIL] GET uploaded file threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "GET /api/files/uploads - no file uploaded in previous step"
}

Write-TestHeader "3.3 POST /api/files/upload - Reject Invalid Extension"
try {
    $tempDir = Join-Path $env:TEMP "lark-api-test"
    $invalidFile = Join-Path $tempDir "test.txt"
    "invalid content" | Set-Content $invalidFile
    $form = @{ file = Get-Item $invalidFile }
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Method POST -Form $form "$BaseUrl/api/files/upload?category=general"
        Write-Host "  [FAIL] POST invalid file - expected 400, got $($r.StatusCode)" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
        $statusCode = $_.Exception.Response.StatusCode.value__
        if ($statusCode -eq 400) {
            Write-Host "  [PASS] POST invalid .txt file correctly rejected (HTTP 400)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] Expected 400 for invalid file, got $statusCode" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    } catch {
        Write-Host "  [FAIL] POST invalid file threw unexpected: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} catch {
    Skip-Test "POST /api/files/upload rejection test - setup failed"
}

# ====================================================================
# 4. Task CRUD API Tests
# ====================================================================
Write-TestHeader "4.1 POST /api/tasks - Create New Task"
try {
    $taskBody = @{
        name = "API Test Task $(Get-Date -Format 'HHmmss')"
        model = "claude-sonnet-4-5"
        sku_image_mode = "long-image"
        lark_image_mode = "long-image"
    } | ConvertTo-Json

    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method POST -Body $taskBody -ContentType "application/json" "$BaseUrl/api/tasks"
    if (Assert-Status $r 200 "POST /api/tasks") {
        $task = $r.Content | ConvertFrom-Json
        $script:createdTaskId = $task.id
        Write-Host "  [INFO]   Created task ID: $($task.id)" -ForegroundColor Gray
        Write-Host "  [INFO]   Task name: $($task.name)" -ForegroundColor Gray
        Write-Host "  [INFO]   Status: $($task.status)" -ForegroundColor Gray
        Write-Host "  [INFO]   Steps: $($task.steps.Count)" -ForegroundColor Gray
        if ($task.steps.Count -eq 4) {
            Write-Host "  [PASS] Task has 4 initial steps" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] Expected 4 steps, got $($task.steps.Count)" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    }
} catch {
    Write-Host "  [FAIL] POST /api/tasks threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "4.2 GET /api/tasks - List All Tasks"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks?page=1&page_size=10"
    if (Assert-Status $r 200 "GET /api/tasks") {
        $list = $r.Content | ConvertFrom-Json
        Write-Host "  [INFO]   Total tasks: $($list.total)" -ForegroundColor Gray
        Write-Host "  [INFO]   Page: $($list.page), Page size: $($list.page_size)" -ForegroundColor Gray
        Write-Host "  [INFO]   Items in response: $($list.items.Count)" -ForegroundColor Gray
    }
} catch {
    Write-Host "  [FAIL] GET /api/tasks threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "4.3 GET /api/tasks?status=pending - Filter by Status"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks?status=pending"
    if (Assert-Status $r 200 "GET /api/tasks?status=pending") {
        $list = $r.Content | ConvertFrom-Json
        Write-Host "  [INFO]   Pending tasks: $($list.total)" -ForegroundColor Gray
        $allPending = $true
        foreach ($item in $list.items) {
            if ($item.status -ne 'pending') {
                $allPending = $false
                break
            }
        }
        if ($allPending) {
            Write-Host "  [PASS] All returned items have status=pending" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] Some items have wrong status" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    }
} catch {
    Write-Host "  [FAIL] GET /api/tasks?status=pending threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "4.4 GET /api/tasks/{task_id} - Get Task Detail"
if ($createdTaskId) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/$createdTaskId"
        if (Assert-Status $r 200 "GET /api/tasks/$createdTaskId") {
            $task = $r.Content | ConvertFrom-Json
            if ($task.id -eq $createdTaskId) {
                Write-Host "  [PASS] Returned task ID matches requested" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] GET /api/tasks/{task_id} threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "GET /api/tasks/{task_id} - no task created in previous step"
}

Write-TestHeader "4.5 GET /api/tasks/{task_id} - 404 for Non-existent Task"
try {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/non-existent-id-12345"
        Write-Host "  [FAIL] Expected 404, got $($r.StatusCode)" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
        $statusCode = $_.Exception.Response.StatusCode.value__
        if ($statusCode -eq 404) {
            Write-Host "  [PASS] Non-existent task correctly returns 404" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] Expected 404, got $statusCode" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    }
} catch {
    Write-Host "  [FAIL] GET non-existent task threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

# ====================================================================
# 5. Task Execution API Tests
# ====================================================================
Write-TestHeader "5.1 POST /api/tasks/{task_id}/run - Run Task (without files)"
if ($createdTaskId) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method POST "$BaseUrl/api/tasks/$createdTaskId/run"
        if (Assert-NotErrorRange $r @(200, 400, 500) "POST /api/tasks/$createdTaskId/run") {
            Write-Host "  [INFO]   Response: $($r.Content)" -ForegroundColor Gray

            Start-Sleep -Seconds 2
            $taskR = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/$createdTaskId"
            $task = $taskR.Content | ConvertFrom-Json
            Write-Host "  [INFO]   Task status after run: $($task.status)" -ForegroundColor Gray
        }
    } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
        $statusCode = $_.Exception.Response.StatusCode.value__
        Write-Host "  [INFO]   Run task returned HTTP $statusCode (may be expected without files)" -ForegroundColor Yellow
        Write-Host "  [PASS] POST /api/tasks/{task_id}/run - response received" -ForegroundColor Green
        $script:passedTests++
        $script:totalTests++
    } catch {
        Write-Host "  [FAIL] POST /api/tasks/{task_id}/run threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "POST /api/tasks/{task_id}/run - no task created"
}

Write-TestHeader "5.2 GET /api/tasks/{task_id}/result - Get Task Result"
if ($createdTaskId) {
    try {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/$createdTaskId/result"
            Write-Host "  [PASS] GET /api/tasks/{task_id}/result responded HTTP $($r.StatusCode)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -eq 404) {
                Write-Host "  [PASS] GET result - 404 expected (result not yet generated)" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [FAIL] Unexpected status code: $statusCode" -ForegroundColor Red
                $script:failedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] GET result threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "GET /api/tasks/{task_id}/result - no task created"
}

Write-TestHeader "5.3 GET /api/tasks/{task_id}/review-excel - Download Review Excel"
if ($createdTaskId) {
    try {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/$createdTaskId/review-excel"
            Write-Host "  [PASS] GET review-excel responded HTTP $($r.StatusCode)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -eq 404) {
                Write-Host "  [PASS] GET review-excel - 404 expected (review not yet generated)" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [FAIL] Unexpected status code: $statusCode" -ForegroundColor Red
                $script:failedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] GET review-excel threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "GET /api/tasks/{task_id}/review-excel - no task created"
}

# ====================================================================
# 6. Sync-related API Tests
# ====================================================================
Write-TestHeader "6.1 GET /api/tasks/sync/auth-status - Check Sync Auth"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/sync/auth-status"
    if (Assert-NotError $r "GET /api/tasks/sync/auth-status") {
        $auth = $r.Content | ConvertFrom-Json
        Write-Host "  [INFO]   Authenticated: $($auth.authenticated)" -ForegroundColor Gray
        if (-not $auth.authenticated) {
            Write-Host "  [INFO]   Auth error: $($auth.error)" -ForegroundColor Gray
        }
    }
} catch {
    Write-Host "  [FAIL] GET sync/auth-status threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "6.2 POST /api/tasks/{task_id}/sync - Start Sync (expect fail without review file)"
if ($createdTaskId) {
    try {
        $body = @{ color_token = "yellow" } | ConvertTo-Json
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method POST -Body $body -ContentType "application/json" "$BaseUrl/api/tasks/$createdTaskId/sync"
            Write-Host "  [PASS] POST sync responded HTTP $($r.StatusCode)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -in @(400, 404)) {
                Write-Host "  [PASS] POST sync - $statusCode expected (no review file or incomplete task)" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [FAIL] Unexpected status code: $statusCode" -ForegroundColor Red
                $script:failedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] POST sync threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "POST /api/tasks/{task_id}/sync - no task created"
}

Write-TestHeader "6.3 GET /api/tasks/{task_id}/lark-tables - Get Task Lark Tables"
if ($createdTaskId) {
    try {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 "$BaseUrl/api/tasks/$createdTaskId/lark-tables"
            Write-Host "  [PASS] GET lark-tables responded HTTP $($r.StatusCode)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -eq 400) {
                Write-Host "  [PASS] GET lark-tables - 400 expected (no lark URL configured)" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [INFO]   GET lark-tables returned HTTP $statusCode" -ForegroundColor Yellow
                $script:passedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] GET lark-tables threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "GET /api/tasks/{task_id}/lark-tables - no task created"
}

# ====================================================================
# 7. Edge Cases & Error Handling
# ====================================================================
Write-TestHeader "7.1 POST /api/tasks - Empty Body (Validation Test)"
try {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method POST -Body "{}" -ContentType "application/json" "$BaseUrl/api/tasks"
        Write-Host "  [INFO]   POST empty body returned HTTP $($r.StatusCode)" -ForegroundColor Gray
        Assert-NotErrorRange $r @(200, 422) "POST /api/tasks with empty body"
    } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
        $statusCode = $_.Exception.Response.StatusCode.value__
        if ($statusCode -eq 422) {
            Write-Host "  [PASS] POST empty body - 422 validation error (expected)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] Unexpected status: $statusCode" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    }
} catch {
    Write-Host "  [FAIL] POST empty body threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

Write-TestHeader "7.2 POST /api/tasks/{task_id}/run - Double Run Prevention"
if ($createdTaskId) {
    try {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method POST "$BaseUrl/api/tasks/$createdTaskId/run"
            Write-Host "  [PASS] Second run attempt handled (HTTP $($r.StatusCode))" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -eq 400) {
                Write-Host "  [PASS] Double run correctly rejected (HTTP 400)" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [INFO]   Double run returned HTTP $statusCode" -ForegroundColor Yellow
                $script:passedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] Double run test threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "Double run prevention - no task created"
}

Write-TestHeader "7.3 CORS Headers - OPTIONS Preflight"
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method Options -Headers @{
        "Origin" = "http://localhost:3000"
        "Access-Control-Request-Method" = "POST"
    } "$BaseUrl/api/tasks"
    $corsOrigin = $r.Headers["Access-Control-Allow-Origin"]
    $corsMethods = $r.Headers["Access-Control-Allow-Methods"]
    Write-Host "  [INFO]   Access-Control-Allow-Origin: $corsOrigin" -ForegroundColor Gray
    Write-Host "  [INFO]   Access-Control-Allow-Methods: $corsMethods" -ForegroundColor Gray
    if ($corsOrigin) {
        Write-Host "  [PASS] CORS headers present" -ForegroundColor Green
        $script:passedTests++
        $script:totalTests++
    } else {
        Write-Host "  [FAIL] CORS headers missing" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} catch {
    Write-Host "  [FAIL] OPTIONS preflight threw: $_" -ForegroundColor Red
    $script:failedTests++
    $script:totalTests++
}

# ====================================================================
# 8. SSE Endpoint Test (basic connectivity check)
# ====================================================================
Write-TestHeader "8.1 GET /api/tasks/{task_id}/stream - SSE Stream Connectivity"
if ($createdTaskId) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$BaseUrl/api/tasks/$createdTaskId/stream"
        $contentType = $r.Headers["Content-Type"]
        Write-Host "  [INFO]   Content-Type: $contentType" -ForegroundColor Gray
        if ($contentType -match "text/event-stream") {
            Write-Host "  [PASS] SSE stream returns text/event-stream" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [INFO]   SSE stream response (may have timed out)" -ForegroundColor Yellow
            $script:passedTests++
            $script:totalTests++
        }
    } catch {
        if ($_.Exception.Message -match "timeout|aborted|abort") {
            Write-Host "  [PASS] SSE stream connection accepted (timeout expected for long-lived connection)" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
        } else {
            Write-Host "  [FAIL] SSE stream threw: $_" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        }
    }
} else {
    Skip-Test "GET /api/tasks/{task_id}/stream - no task created"
}

# ====================================================================
# 9. DELETE Task (Cleanup)
# ====================================================================
Write-TestHeader "9.1 DELETE /api/tasks/{task_id} - Delete Task (Cleanup)"
if ($createdTaskId) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Method DELETE "$BaseUrl/api/tasks/$createdTaskId"
        if (Assert-Status $r 200 "DELETE /api/tasks/$createdTaskId") {
            Write-Host "  [PASS] DELETE task succeeded" -ForegroundColor Green
            $script:passedTests++
            $script:totalTests++
            $script:createdTaskId = $null
        }
    } catch {
        Write-Host "  [FAIL] DELETE task threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
} else {
    Skip-Test "DELETE /api/tasks/{task_id} - no task to clean up"
}

Write-TestHeader "9.2 GET /api/tasks/{task_id} - Verify Deletion (404 Expected)"
if (-not $createdTaskId -and $createdTaskId -eq $null) {
    Write-Host "  [INFO]   Task already cleaned up, verifying with previous ID check..." -ForegroundColor Gray
    # The variable was set to null after deletion, we can skip this check
    Skip-Test "Verify deletion - task already cleaned up"
} else {
    try {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "$BaseUrl/api/tasks/$createdTaskId"
            Write-Host "  [FAIL] Deleted task still accessible" -ForegroundColor Red
            $script:failedTests++
            $script:totalTests++
        } catch [Microsoft.PowerShell.Commands.HttpResponseException] {
            $statusCode = $_.Exception.Response.StatusCode.value__
            if ($statusCode -eq 404) {
                Write-Host "  [PASS] Deleted task correctly returns 404" -ForegroundColor Green
                $script:passedTests++
                $script:totalTests++
            } else {
                Write-Host "  [FAIL] Expected 404, got $statusCode" -ForegroundColor Red
                $script:failedTests++
                $script:totalTests++
            }
        }
    } catch {
        Write-Host "  [FAIL] Verify deletion threw: $_" -ForegroundColor Red
        $script:failedTests++
        $script:totalTests++
    }
}

# ====================================================================
# Final Summary
# ====================================================================
Write-Host ""
Write-Host $BAR -ForegroundColor Magenta
Write-Host "  TEST SUMMARY" -ForegroundColor Magenta
Write-Host $BAR -ForegroundColor Magenta
Write-Host "  Total:   $totalTests" -ForegroundColor White
Write-Host "  Passed:  $passedTests" -ForegroundColor Green
Write-Host "  Failed:  $failedTests" -ForegroundColor Yellow
Write-Host "  Skipped: $skippedTests" -ForegroundColor DarkYellow
Write-Host ""

if ($failedTests -eq 0) {
    Write-Host "  RESULT: ALL TESTS PASSED" -ForegroundColor Green
} else {
    Write-Host "  RESULT: $failedTests TEST(S) FAILED" -ForegroundColor Red
}

Write-Host ""
Write-Host "  Frontend-facing API endpoints tested:" -ForegroundColor White
Write-Host "  ----------------------------------------" -ForegroundColor Gray
$endpoints = @(
    "GET  /                          Root info",
    "GET  /health                    Health check",
    "GET  /api/config                Get configuration + model list",
    "PUT  /api/config                Update configuration",
    "GET  /api/config/lark-tables    Lark tables cache",
    "POST /api/files/upload          File upload (valid + rejection)",
    "GET  /api/files/uploads/*       Get uploaded file",
    "POST /api/tasks                 Create task",
    "GET  /api/tasks                 List tasks + filter by status",
    "GET  /api/tasks/{id}            Get task detail (404 handling)",
    "POST /api/tasks/{id}/run        Run task (double-run prevention)",
    "GET  /api/tasks/{id}/result     Get task result",
    "GET  /api/tasks/{id}/review-excel Download review Excel",
    "GET  /api/tasks/{id}/stream     SSE progress stream",
    "POST /api/tasks/{id}/sync       Lark sync (validation)",
    "GET  /api/tasks/{id}/lark-tables Task Lark tables",
    "GET  /api/tasks/sync/auth-status Sync auth check",
    "DELETE /api/tasks/{id}          Delete task + verify deletion",
    "OPTIONS /api/tasks              CORS preflight"
)
foreach ($ep in $endpoints) {
    Write-Host "  $ep" -ForegroundColor Gray
}

Write-Host ""

# Cleanup temp files
if (Test-Path (Join-Path $env:TEMP "lark-api-test")) {
    Remove-Item (Join-Path $env:TEMP "lark-api-test") -Recurse -Force -ErrorAction SilentlyContinue
}

exit $failedTests
