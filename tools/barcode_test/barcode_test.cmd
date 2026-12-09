@echo off
REM Barcode read test. Examples:
REM   barcode_test --webcam 0 --show --min-width 190
REM   barcode_test --rtsp "rtsp://user:pass@192.168.1.50:554/stream1" --show --min-width 190 --rotate-image 180
REM   barcode_test --camera 1 --password yourpass
REM   barcode_test --image samples\
cd /d "%~dp0"
python -c "import zxingcpp, cv2" 2>nul || (
  echo Installing required libraries...
  python -m pip install -r requirements.txt || exit /b 1
)
python barcode_test.py %*
