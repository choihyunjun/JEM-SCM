@echo off
chcp 65001 >nul
rem 경신 라벨 프린터 설치: 이 PC에 설치된 프린터 가운데 라벨을 찍을 복합기를 고르면,
rem 그 프린터를 "경신 라벨(트레이3)" 이름으로 한 번 더 등록하고 기본값을 트레이 3 / 라벨용지로 맞춘다.
rem PC마다, 사용자마다 한 번만 실행하면 된다. 원래 프린터의 설정은 바꾸지 않는다.
title 경신 라벨 프린터 설치
powershell -NoProfile -Command "$t = [IO.File]::ReadAllText('%~f0', [Text.Encoding]::UTF8); Invoke-Expression $t.Substring($t.LastIndexOf('#LABEL-SETUP'))"
echo.
pause
exit /b

#LABEL-SETUP
$ErrorActionPreference = 'Stop'
$name = '경신 라벨(트레이3)'
try {
    Write-Host ''
    Write-Host '경신 라벨 프린터를 설치합니다.'
    Write-Host '라벨을 찍을 복합기를 고르면, 그 프린터를 트레이 3 / 라벨용지 전용으로 하나 더 등록합니다.'
    Write-Host ''

    # 1. 이 PC의 프린터 목록 (가상 프린터와 이미 만든 라벨 프린터는 뺀다)
    $skip = 'Print to PDF|XPS Document Writer|OneNote|Fax|팩스'
    $list = @(Get-Printer | Where-Object { $_.Name -ne $name -and $_.Name -notmatch $skip -and $_.DriverName -notmatch $skip } | Sort-Object Name)
    if (-not $list) {
        Write-Host '[중단] 이 PC에 설치된 프린터가 없습니다. 먼저 복합기를 설치한 뒤 다시 실행해 주세요.' -ForegroundColor Red
        return
    }
    for ($i = 0; $i -lt $list.Count; $i++) {
        Write-Host ('  ' + ($i + 1) + '. ' + $list[$i].Name + '   (' + $list[$i].DriverName + ')')
    }
    Write-Host ''
    $pick = Read-Host ('라벨을 찍을 프린터 번호를 넣고 Enter (1~' + $list.Count + ')')
    $number = 0
    if (-not [int]::TryParse(('' + $pick).Trim(), [ref]$number) -or $number -lt 1 -or $number -gt $list.Count) {
        Write-Host '[중단] 번호를 알 수 없습니다. 파일을 다시 실행해 목록의 번호를 넣어 주세요.' -ForegroundColor Red
        return
    }
    $source = $list[$number - 1]
    Write-Host ''
    if ($source.Type -eq 'Connection') {
        Write-Host '[중단] 고른 프린터는 다른 PC나 서버에서 공유받은 프린터라 이 방법으로 복사할 수 없습니다.' -ForegroundColor Red
        Write-Host '       담당자에게 알려 주세요.'
        return
    }

    # 2. 같은 드라이버·같은 연결로 라벨 프린터를 등록한다 (전에 다른 프린터로 만들어 둔 것이 있으면 바꾼다)
    $label = Get-Printer | Where-Object { $_.Name -eq $name }
    if ($label -and ($label.DriverName -ne $source.DriverName -or $label.PortName -ne $source.PortName)) {
        Remove-Printer -Name $name
        $label = $null
    }
    if (-not $label) {
        Add-Printer -Name $name -DriverName $source.DriverName -PortName $source.PortName
        Write-Host ('1. 프린터 추가: ' + $name + '  (원본: ' + $source.Name + ')')
    } else {
        Write-Host ('1. 프린터가 이미 있습니다: ' + $name + '  (원본: ' + $source.Name + ')')
    }

    # 3. 그 드라이버가 가진 급지함·용지 종류 가운데 트레이 3과 라벨용지를 찾는다 (이름은 드라이버마다 다르다)
    Add-Type -AssemblyName System.Printing
    Add-Type -AssemblyName ReachFramework
    $queue = (New-Object System.Printing.LocalPrintServer).GetPrintQueue($name)
    $caps = New-Object System.Xml.XmlDocument
    $caps.Load($queue.GetPrintCapabilitiesAsXml())
    $ns = New-Object System.Xml.XmlNamespaceManager($caps.NameTable)
    $ns.AddNamespace('psf', 'http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework')
    function Find-Choice($feature, $byName, $byLabel) {
        $options = @($caps.SelectNodes("//psf:Feature[@name='psk:$feature']/psf:Option", $ns))
        $rows = foreach ($option in $options) {
            $shown = $option.SelectSingleNode("psf:Property[@name='psk:DisplayName']/psf:Value", $ns)
            [pscustomobject]@{ Node = $option; Name = $option.GetAttribute('name'); Label = $(if ($shown) { $shown.InnerText } else { '' }) }
        }
        $hit = $rows | Where-Object { ($_.Name -split ':')[-1] -match $byName } | Select-Object -First 1
        if (-not $hit) { $hit = $rows | Where-Object { $_.Label -match $byLabel } | Select-Object -First 1 }
        return $hit
    }
    $tray = Find-Choice 'JobInputBin' '^(Tray|Cassette|Drawer)_?3$' '^\s*(Tray|트레이|용지함|카세트|Cassette|Drawer)\s*3\s*$'
    $paper = Find-Choice 'PageMediaType' '^Labels?$' '라벨|Label'

    $parts = ''
    $spaces = @{}
    foreach ($entry in @(@('JobInputBin', $tray), @('PageMediaType', $paper))) {
        if (-not $entry[1]) { continue }
        $prefix = ($entry[1].Name -split ':')[0]
        $spaces[$prefix] = $entry[1].Node.GetNamespaceOfPrefix($prefix)
        $parts += '<psf:Feature name="psk:' + $entry[0] + '"><psf:Option name="' + $entry[1].Name + '" /></psf:Feature>'
    }
    if ($parts) {
        $spaces['psf'] = 'http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework'
        $spaces['psk'] = 'http://schemas.microsoft.com/windows/2003/08/printing/printschemakeywords'
        $declare = ($spaces.Keys | ForEach-Object { 'xmlns:' + $_ + '="' + $spaces[$_] + '"' }) -join ' '
        $want = '<?xml version="1.0" encoding="UTF-8"?><psf:PrintTicket ' + $declare + ' version="1">' + $parts + '</psf:PrintTicket>'
        $stream = New-Object System.IO.MemoryStream(,[Text.Encoding]::UTF8.GetBytes($want))
        $merged = $queue.MergeAndValidatePrintTicket($queue.UserPrintTicket, (New-Object System.Printing.PrintTicket($stream)))
        $queue.UserPrintTicket = $merged.ValidatedPrintTicket
        $queue.Commit()
    }

    # 4. 들어갔는지 다시 읽어 확인한다
    $check = (New-Object System.Printing.LocalPrintServer).GetPrintQueue($name).UserPrintTicket.GetXmlStream()
    $check.Position = 0
    $text = (New-Object System.IO.StreamReader($check)).ReadToEnd()
    $trayDone = $tray -and ($text -match ('JobInputBin">\s*<psf:Option name="' + [regex]::Escape($tray.Name) + '"'))
    $paperDone = $paper -and ($text -match ('PageMediaType">\s*<psf:Option name="' + [regex]::Escape($paper.Name) + '"'))
    Write-Host ('2. 급지함: ' + $(if ($trayDone) { $tray.Label + ' 로 맞춤' } else { '맞추지 못함' }))
    Write-Host ('3. 용지 종류: ' + $(if ($paperDone) { $paper.Label + ' 로 맞춤' } else { '맞추지 못함' }))
    Write-Host ''
    if ($trayDone -and $paperDone) {
        Write-Host '[완료] 라벨을 찍을 때 인쇄 창에서 프린터를 "경신 라벨(트레이3)"로 고르면 됩니다.' -ForegroundColor Green
        Write-Host '       일반 문서는 지금까지 쓰던 프린터로 그대로 찍으세요.'
    } else {
        Write-Host '[확인 필요] 프린터는 추가했지만 이 드라이버에서 트레이 3 또는 라벨용지 항목을 찾지 못했습니다.' -ForegroundColor Yellow
        Write-Host '            설정 > 프린터에서 "경신 라벨(트레이3)"의 인쇄 기본 설정을 열어 직접 맞춰 주세요.'
        Write-Host '            한 번 맞춰 두면 그 뒤로는 그대로 남습니다.'
    }
} catch {
    Write-Host ('[실패] ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host '       이 창의 내용을 담당자에게 알려 주세요.'
}
