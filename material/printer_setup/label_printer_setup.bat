@echo off
chcp 65001 >nul
rem 경신 라벨 프린터 설치: 3공장 사무실 복합기를 "경신 라벨(트레이3)" 이름으로 한 번 더 등록하고
rem 그 프린터의 기본값을 트레이 3 / 라벨용지로 맞춘다. PC마다, 사용자마다 한 번만 실행하면 된다.
title 경신 라벨 프린터 설치
powershell -NoProfile -Command "$t = [IO.File]::ReadAllText('%~f0', [Text.Encoding]::UTF8); Invoke-Expression $t.Substring($t.LastIndexOf('#LABEL-SETUP'))"
echo.
pause
exit /b

#LABEL-SETUP
$ErrorActionPreference = 'Stop'
$name = '경신 라벨(트레이3)'
$driver = 'FX ApeosPort-IV C3370*'
try {
    Write-Host ''
    Write-Host '경신 라벨 프린터를 설치합니다.'
    Write-Host ''
    $label = Get-Printer | Where-Object { $_.Name -eq $name }
    if (-not $label) {
        # 이 PC에 이미 있는 3공장 복합기 등록에서 드라이버와 연결(포트)을 그대로 가져온다
        $found = @(Get-Printer | Where-Object { $_.DriverName -like $driver })
        $source = @($found | Where-Object { $_.Name -like '*3공장*' }) + $found | Select-Object -First 1
        if (-not $source) {
            Write-Host '[중단] 이 PC에 3공장 사무실 프린터(FX ApeosPort-IV C3370)가 등록되어 있지 않습니다.' -ForegroundColor Red
            Write-Host '       먼저 그 프린터를 설치한 뒤 이 파일을 다시 실행해 주세요.'
            return
        }
        Add-Printer -Name $name -DriverName $source.DriverName -PortName $source.PortName
        Write-Host ('1. 프린터 추가: ' + $name + '  (원본: ' + $source.Name + ')')
    } else {
        Write-Host ('1. 프린터가 이미 있습니다: ' + $name)
    }

    Add-Type -AssemblyName System.Printing
    Add-Type -AssemblyName ReachFramework
    $queue = (New-Object System.Printing.LocalPrintServer).GetPrintQueue($name)
    $want = '<?xml version="1.0" encoding="UTF-8"?><psf:PrintTicket xmlns:psf="http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema" version="1" xmlns:ns0000="http://schemas.fujixerox.co.jp/printing/2005/08/printticket" xmlns:psk="http://schemas.microsoft.com/windows/2003/08/printing/printschemakeywords"><psf:Feature name="psk:JobInputBin"><psf:Option name="ns0000:Tray3" /></psf:Feature><psf:Feature name="psk:PageMediaType"><psf:Option name="ns0000:Label" /></psf:Feature></psf:PrintTicket>'
    $stream = New-Object System.IO.MemoryStream(,[Text.Encoding]::UTF8.GetBytes($want))
    $merged = $queue.MergeAndValidatePrintTicket($queue.UserPrintTicket, (New-Object System.Printing.PrintTicket($stream)))
    $queue.UserPrintTicket = $merged.ValidatedPrintTicket
    $queue.Commit()

    # 들어갔는지 다시 읽어 확인한다
    $check = (New-Object System.Printing.LocalPrintServer).GetPrintQueue($name).UserPrintTicket.GetXmlStream()
    $check.Position = 0
    $text = (New-Object System.IO.StreamReader($check)).ReadToEnd()
    $tray = $text -match 'JobInputBin">\s*<psf:Option name="ns0000:Tray3"'
    $paper = $text -match 'PageMediaType">\s*<psf:Option name="ns0000:Label"'
    if ($tray -and $paper) {
        Write-Host '2. 기본값: 트레이 3 / 라벨용지'
        Write-Host ''
        Write-Host '[완료] 라벨을 찍을 때 인쇄 창에서 프린터를 "경신 라벨(트레이3)"로 고르면 됩니다.' -ForegroundColor Green
        Write-Host '       일반 문서는 지금까지 쓰던 프린터로 그대로 찍으세요.'
    } else {
        Write-Host '[확인 필요] 프린터는 추가했지만 트레이 3 / 라벨용지 기본값이 들어가지 않았습니다.' -ForegroundColor Yellow
        Write-Host '            설정 > 프린터에서 "경신 라벨(트레이3)"의 인쇄 기본 설정을 직접 맞춰 주세요.'
    }
} catch {
    Write-Host ('[실패] ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host '       이 창의 내용을 담당자에게 알려 주세요.'
}
