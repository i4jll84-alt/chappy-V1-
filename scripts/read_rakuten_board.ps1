# Regular research recorder owns this process and its separate unsaved workbook.
# Only read-only RssMarket information formulas; no orders, accounts, or macros.
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$book=$null
$binding=$null
$fields=@('銘柄コード','市場コード','市場名称','現在日付','現在値','現在値詳細時刻','現在値フラグ',
    '始値','始値詳細時刻','安値','安値詳細時刻',
    '最良買気配値','最良売気配値','最良買気配数量','最良売気配数量',
    '最良買気配詳細時刻','最良売気配詳細時刻','特別買気配フラグ','特別売気配フラグ')
function Close-BoardBook {
    if($null -ne $script:book){
        for($attempt=0;$attempt -lt 3;$attempt++){
            try{$script:book.Close($false);break}catch{Start-Sleep -Milliseconds 200}
        }
    }
    $script:book=$null
    $script:binding=$null
}
function Test-BoardFormula($actual,$wanted){
    return ($actual -is [string] -and ($actual -creplace '^=@?(?:_xll\.)?','=') -ceq $wanted)
}
try {
    while($null -ne ($line=[Console]::ReadLine())){
        $result=@{state='unavailable';reason='excel_unavailable';items=@()}
        $stage='request'
        try {
            $req=$line | ConvertFrom-Json
            $codes=@($req.codes)
            if($codes.Count -eq 0 -or $codes.Count -gt 500 -or
                @($codes | Where-Object {$_ -isnot [string] -or $_ -cnotmatch '^[0-9][0-9A-Z]{3}$'}).Count -or
                @($codes | Sort-Object -Unique).Count -ne $codes.Count){throw 'invalid_request'}
            $stage='attach'
            $excel=[Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
            if(-not $excel.Ready){throw 'excel_busy'}
            if($null -eq $book){
                $stage='subscribe_book'
                $book=$excel.Workbooks.Add(-4167)
                $sheet=$book.Worksheets.Item(1)
                $sheet.Name='楽天板観測'
                $book.Windows.Item(1).Visible=$false
                $book.Saved=$true
            }
            $key=$codes -join ','
            $changed=$binding -cne $key
            $range=$sheet.Range("A1:S$($codes.Count)")
            if($changed){
                $stage='subscribe'
                $binding=$null
                $sheet.UsedRange.ClearContents() | Out-Null
                $formulas=New-Object 'object[,]' $codes.Count,$fields.Count
                for($i=0;$i -lt $codes.Count;$i++){
                    for($j=0;$j -lt $fields.Count;$j++){
                        $formulas[$i,$j]='=RssMarket("'+$codes[$i]+'.T","'+$fields[$j]+'")'
                    }
                }
                $range.Formula2=$formulas
                $binding=$key
                $subscribedAt=[DateTime]::UtcNow.ToString('o')
                $book.Saved=$true
            }
            $stage='snapshot'
            if(-not $excel.Ready){throw 'excel_busy'}
            $before=$range.Formula2
            $values=$range.Value2
            $after=$range.Formula2
            # Contact time after actual snapshot; no substitution of market clocks.
            $knownAt=[DateTime]::UtcNow.ToString('o')
            $ready=[bool]$excel.Ready
            $done=$excel.CalculationState -eq 0
            $items=@()
            for($i=1;$i -le $codes.Count;$i++){
                $raw=@{}
                $errors=@()
                $verified=$true
                for($j=1;$j -le $fields.Count;$j++){
                    $wanted='=RssMarket("'+$codes[$i-1]+'.T","'+$fields[$j-1]+'")'
                    $verified=$verified -and (Test-BoardFormula $before[$i,$j] $wanted) -and (Test-BoardFormula $after[$i,$j] $wanted)
                    $v=$values[$i,$j]
                    if($v -is [Runtime.InteropServices.ErrorWrapper] -or
                        (($v -is [int] -or $v -is [double]) -and $v -lt -2146820000) -or
                        ($v -is [string] -and $v -match '^#(?:N/A|NAME\?|VALUE!|REF!|DIV/0!|NUM!|NULL!|SPILL!|CALC!)$')){
                        $errors+=,$fields[$j-1]
                        $v=@{_excel_error=[string]$v;text=[string]$range.Cells.Item($i,$j).Text}
                    }
                    $raw[$fields[$j-1]]=$v
                }
                $raw._capture=@{formula_verified=$verified;excel_ready=$ready;calculation_done=$done;
                    requested_symbol=($codes[$i-1]+'.T');fields_present=$fields;error_fields=$errors;
                    subscribed_at=$subscribedAt;subscription_changed=$changed;quote_condition_coverage='special_only'}
                $items+=@{symbol=$codes[$i-1];known_at=$knownAt;fields=$raw}
            }
            $result=@{state='read';items=$items}
        } catch {
            $reason=if($_.Exception.Message -in @('excel_busy','invalid_request')){$_.Exception.Message}else{'excel_unavailable'}
            $result=@{state='unavailable';reason=$reason;stage=$stage;items=@()}
            if($reason -ne 'excel_busy'){Close-BoardBook}
        }
        [Console]::WriteLine(($result | ConvertTo-Json -Depth 8 -Compress))
        [Console]::Out.Flush()
    }
} finally {Close-BoardBook}
