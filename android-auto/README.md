# Curb Pay for Android Auto

Small Kotlin companion module built with the **Android for Cars App Library (`androidx.car.app:app:1.7.0`)** under the **`POI`** (parking) category, wired to the Curb Pay web backend (`POST /api/curb/meters`).

## What it does
- **Car screen (`MetersListScreen`, `PlaceListMapTemplate`)**: pulls the phone's GPS location, calls `/api/curb/meters`, renders up to 5 nearby active SF meters with map markers, distances (`DistanceSpan`), and color-coded curb-cap warnings (`Red`, `Yellow`, `Green`).
- **Meter detail (`MeterDetailScreen`, `PaneTemplate`)**: displays the exact numeric zone ID, street address, and cap-color safety warning, with a **Pay on phone** action that sends a high-priority notification opening the payment site / Curb Pay web app on your phone (keeping checkout off the car screen).
- **Phone setup (`MainActivity`)**: lets you configure the HTTPS server URL and Firebase ID token, or open the Curb Pay web app directly (`/?auto=1`).

## Build & unit test
```bash
cd android-auto
gradle testDebugUnitTest assembleDebug
```
*(In Android Studio, open `android-auto/` directly and run the `app` configuration.)*

## Test on Google's Desktop Head Unit (DHU)
1. Install **Android Auto Desktop Head Unit Emulator** from Android Studio SDK Manager (`SDK Tools`).
2. Enable Developer Mode in Android Auto on your phone (tap version 10 times) and turn on **Unknown sources** so debug APKs appear.
3. Connect the phone over USB, forward the DHU port, and start DHU:
   ```bash
   adb install -r app/build/outputs/apk/debug/app-debug.apk
   adb forward tcp:5277 tcp:5277
   $ANDROID_HOME/extras/google/auto/desktop-head-unit
   ```
4. Launch **Curb Pay** on the DHU screen. In debug builds `HostValidator.ALLOW_ALL_HOSTS_VALIDATOR` is enabled for DHU; release builds lock down to the allowlist.

## Notes
- **Authentication:** this starter reads a Firebase ID token configured in `MainActivity` so it works immediately against the existing server allowlist without bundling `google-services.json`. For daily driving (ID tokens expire hourly), replace the token field with **Google Credential Manager / Firebase Auth Android SDK** so refresh happens automatically.
- **No payment/card handling in the car UI:** templated POI apps cannot embed arbitrary WebViews or card checkouts while driving; **Pay on phone** safely hands off to your phone browser.
