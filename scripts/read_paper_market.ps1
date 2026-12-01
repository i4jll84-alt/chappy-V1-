# Serve the paper monitor through stdin/stdout. This process owns only its unsaved workbook.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$book = $null
$watch = $null
$binding = $null

function Close-MonitorBook {
    if ($null -ne $script:book) {
        for ($attempt=0; $attempt -lt 5; $attempt++) {
            try { $script:book.Close($false); break } catch {
                if ($attempt -lt 4) {Start-Sleep -Milliseconds 300}
            }
        }
    }
    $script:book = $null
    $script:watch = $null
    $script:binding = $null
}

try {
    while ($null -ne ($line = [Console]::ReadLine())) {
        $result = @{state='waiting'; quotes=@{}; bars=@()}
        try {
            $req = $line | ConvertFrom-Json
            $codes = @($req.codes)
            $selected = [string]$req.code
            $period = [string]$req.period
            if ($codes.Count -eq 0 -or @($codes | Where-Object {$_ -cnotmatch '^[0-9][0-9A-Z]{3}0$'}).Count -or
                ($selected -and $selected -cnotin $codes) -or $period -cnotin @('5M','15M')) {throw 'invalid_request'}
            if ($null -eq $book) {
                $excel = [Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
                if (-not $excel.Ready) {throw 'excel_busy'}
                $book = $excel.Workbooks.Add(-4167)
                $quotes = $book.Worksheets.Item(1)
                $quotes.Name = '保有価格'
                $chart = $book.Worksheets.Add()
                $chart.Name = '選択銘柄'
                $headers = @('日付','時刻','始値','高値','安値','終値')
                for ($i=0; $i -lt $headers.Count; $i++) {
                    $chart.Cells.Item(2, $i+1) = $headers[$i]
                }
                $book.Windows.Item(1).Visible = $false
                $book.Saved = $true
            }
            if (-not $excel.Ready) {throw 'excel_busy'}
            $key = $codes -join ','
            $fields = @('銘柄コード','現在日付','現在値詳細時刻','現在値')
            if ($watch -cne $key) {
                $watch = $null
                $quotes.UsedRange.ClearContents() | Out-Null
                $formulas = New-Object 'object[,]' $codes.Count,4
                for ($i=0; $i -lt $codes.Count; $i++) {
                    $sym = $codes[$i].Substring(0,4) + '.T'
                    for ($j=0; $j -lt 4; $j++) {
                        $formulas[$i,$j] = '=RssMarket("'+$sym+'","'+$fields[$j]+'")'
                    }
                }
                $quotes.Range("A1:D$($codes.Count)").Formula2 = $formulas
                $watch = $key
                $book.Saved = $true
            }
            $matrix = $quotes.Range("A1:D$($codes.Count)").Value2
            for ($i=1; $i -le $codes.Count; $i++) {
                $code = $codes[$i-1]
                if ([string]$matrix[$i,1] -ceq $code.Substring(0,4)) {
                    $result.quotes[$code] = @($matrix[$i,2],$matrix[$i,3],$matrix[$i,4])
                }
            }
            $newBinding = "$selected/$period"
            $limit = if ($period -eq '5M') {80} else {30}
            if ($binding -cne $newBinding) {
                $binding = $null
                $previousEnd = [Math]::Max(3, [int]$chart.Cells.Item(1048576,1).End(-4162).Row)
                $chart.Range('A1').ClearContents() | Out-Null
                $chart.Range("A3:F$previousEnd").ClearContents() | Out-Null
                if ($selected) {
                    $formula = '=RssChart(A2:F2,"'+$selected.Substring(0,4)+'.T","'+$period+'",'+$limit+')'
                    $chart.Range('A1').Formula2 = $formula
                }
                $binding = $newBinding
                $book.Saved = $true
            } elseif ($selected) {
                $message = ([string]$chart.Range('A1').Value2) -split '=>',2
                if ($message.Count -eq 2 -and ($message[0].Trim() -creplace '^=@?(?:_xll\.)?','=') -ceq $formula -and $message[1].Trim() -ceq '配信中') {
                    $bars = [Collections.Generic.List[object]]::new()
                    $end = [Math]::Max(3, [int]$chart.Cells.Item(1048576,1).End(-4162).Row)
                    $first = [Math]::Max(3, $end-$limit-1)
                    $values = $chart.Range("A${first}:F$end").Value2
                    for ($i=1; $i -le $values.GetLength(0); $i++) {
                        if ($null -ne $values[$i,3] -and $null -ne $values[$i,6]) {
                            $bars.Add(@($values[$i,1],$values[$i,2],$values[$i,3],$values[$i,4],$values[$i,5],$values[$i,6]))
                        }
                    }
                    $result.bars = $bars
                }
            }
            $result.state = 'read'
        } catch {
            $result.state = 'excel_wait'
            if ($_.Exception.Message -ne 'excel_busy') {Close-MonitorBook}
        }
        [Console]::WriteLine(($result | ConvertTo-Json -Depth 5 -Compress))
        [Console]::Out.Flush()
    }
} finally {
    Close-MonitorBook
}
