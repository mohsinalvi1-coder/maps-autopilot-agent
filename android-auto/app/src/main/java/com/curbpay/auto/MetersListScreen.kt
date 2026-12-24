package com.curbpay.auto

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationManager
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.text.SpannableString
import android.text.Spanned
import androidx.car.app.CarContext
import androidx.car.app.CarToast
import androidx.car.app.Screen
import androidx.car.app.model.Action
import androidx.car.app.model.ActionStrip
import androidx.car.app.model.CarColor
import androidx.car.app.model.CarLocation
import androidx.car.app.model.Distance
import androidx.car.app.model.DistanceSpan
import androidx.car.app.model.ForegroundCarColorSpan
import androidx.car.app.model.ItemList
import androidx.car.app.model.MessageTemplate
import androidx.car.app.model.Metadata
import androidx.car.app.model.Place
import androidx.car.app.model.PlaceListMapTemplate
import androidx.car.app.model.PlaceMarker
import androidx.car.app.model.Row
import androidx.car.app.model.Template
import androidx.core.content.ContextCompat
import java.util.concurrent.Executors

class MetersListScreen(carContext: CarContext) : Screen(carContext) {
    private val prefs = CurbPrefs(carContext)
    private val api = CurbApiClient()
    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())

    private var loading = false
    private var started = false
    private var errorText: String? = null
    private var needsAuth = false
    private var response: MetersResponse? = null

    override fun onGetTemplate(): Template {
        if (!hasLocationPermission()) {
            return MessageTemplate.Builder("Allow location access to find curb meters right next to your car.")
                .setTitle("Curb Pay")
                .setHeaderAction(Action.APP_ICON)
                .addAction(
                    Action.Builder()
                        .setTitle("Allow location")
                        .setOnClickListener { requestLocationAndRefresh() }
                        .build()
                )
                .build()
        }

        if (!started) {
            started = true
            refreshMeters()
        }

        if (loading) {
            return PlaceListMapTemplate.Builder()
                .setTitle("Curb Pay")
                .setHeaderAction(Action.APP_ICON)
                .setLoading(true)
                .build()
        }

        val err = errorText
        if (err != null) {
            val builder = MessageTemplate.Builder(err)
                .setTitle("Curb Pay")
                .setHeaderAction(Action.APP_ICON)
                .addAction(
                    Action.Builder()
                        .setTitle("Retry")
                        .setOnClickListener { refreshMeters() }
                        .build()
                )
            if (needsAuth) {
                builder.addAction(
                    Action.Builder()
                        .setTitle("Open phone")
                        .setOnClickListener { openPhoneApp() }
                        .build()
                )
            }
            return builder.build()
        }

        val data = response
        if (data == null || !data.inSf || data.meters.isEmpty()) {
            val msg = if (data != null && !data.inSf) {
                "Outside San Francisco — use Curb Pay on your phone to snap a sign anywhere."
            } else {
                "No active SF meters found near your GPS position."
            }
            return MessageTemplate.Builder(msg)
                .setTitle("Curb Pay")
                .setHeaderAction(Action.APP_ICON)
                .addAction(
                    Action.Builder()
                        .setTitle("Refresh")
                        .setOnClickListener { refreshMeters() }
                        .build()
                )
                .addAction(
                    Action.Builder()
                        .setTitle("Open phone")
                        .setOnClickListener { openPhoneApp() }
                        .build()
                )
                .build()
        }

        val listBuilder = ItemList.Builder()
        // PlaceListMapTemplate supports up to 6 rows; DataSF lookup already returns <= 5.
        for (meter in data.meters.take(6)) {
            val color = capCarColor(meter.cap.level)
            val line = SpannableString("  \u00b7  ${meter.cap.label}  \u00b7  ${meter.streetAddress}")
            line.setSpan(
                DistanceSpan.create(Distance.create(meter.distanceMeters.toDouble(), Distance.UNIT_METERS)),
                0,
                1,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE,
            )
            if (meter.cap.level != "ok") {
                val start = line.indexOf(meter.cap.label)
                if (start >= 0) {
                    line.setSpan(
                        ForegroundCarColorSpan.create(color),
                        start,
                        start + meter.cap.label.length,
                        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE,
                    )
                }
            }

            val place = Place.Builder(CarLocation.create(meter.lat, meter.lng))
                .setMarker(PlaceMarker.Builder().setColor(color).build())
                .build()

            listBuilder.addItem(
                Row.Builder()
                    .setTitle(meter.postId.ifBlank { meter.zoneDigits })
                    .addText(line)
                    .setMetadata(Metadata.Builder().setPlace(place).build())
                    .setOnClickListener {
                        screenManager.push(MeterDetailScreen(carContext, meter, data))
                    }
                    .build()
            )
        }

        val actions = ActionStrip.Builder()
            .addAction(
                Action.Builder()
                    .setTitle("Refresh")
                    .setOnClickListener { refreshMeters() }
                    .build()
            )
            .build()

        return PlaceListMapTemplate.Builder()
            .setTitle("Curb Pay")
            .setHeaderAction(Action.APP_ICON)
            .setActionStrip(actions)
            .setCurrentLocationEnabled(true)
            .setItemList(listBuilder.build())
            .build()
    }

    private fun hasLocationPermission(): Boolean {
        val fine = ContextCompat.checkSelfPermission(carContext, Manifest.permission.ACCESS_FINE_LOCATION)
        val coarse = ContextCompat.checkSelfPermission(carContext, Manifest.permission.ACCESS_COARSE_LOCATION)
        return fine == PackageManager.PERMISSION_GRANTED || coarse == PackageManager.PERMISSION_GRANTED
    }

    private fun requestLocationAndRefresh() {
        carContext.requestPermissions(
            listOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION)
        ) { granted, _ ->
            if (granted.isNotEmpty()) {
                refreshMeters()
            } else {
                CarToast.makeText(carContext, "Location permission is required.", CarToast.LENGTH_SHORT).show()
            }
        }
    }

    @SuppressLint("MissingPermission")
    private fun lastKnownLocation(): Location? {
        val lm = carContext.getSystemService(Context.LOCATION_SERVICE) as LocationManager
        val providers = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER)
        return providers.mapNotNull { p ->
            runCatching { lm.getLastKnownLocation(p) }.getOrNull()
        }.maxByOrNull { it.time }
    }

    private fun refreshMeters() {
        if (!hasLocationPermission()) {
            invalidate()
            return
        }
        val loc = lastKnownLocation()
        if (loc == null) {
            errorText = "Waiting for GPS fix. Try Refresh in a moment."
            needsAuth = false
            loading = false
            invalidate()
            return
        }

        loading = true
        errorText = null
        needsAuth = false
        invalidate()

        val serverUrl = prefs.serverUrl
        val token = prefs.idToken
        executor.execute {
            val result = api.fetchMeters(serverUrl, token, loc.latitude, loc.longitude)
            mainHandler.post {
                loading = false
                when (result) {
                    is ApiResult.Ok -> {
                        response = result.value
                        errorText = null
                        needsAuth = false
                    }
                    is ApiResult.Unauthorized -> {
                        errorText = result.message
                        needsAuth = true
                    }
                    is ApiResult.Error -> {
                        errorText = result.message
                        needsAuth = false
                    }
                }
                invalidate()
            }
        }
    }

    private fun openPhoneApp() {
        val url = CurbModels.buildPhoneHandoffUrl(prefs.serverUrl)
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        runCatching { carContext.startActivity(intent) }
        CarToast.makeText(carContext, "Open Curb Pay on your phone.", CarToast.LENGTH_SHORT).show()
    }

    private fun capCarColor(level: String): CarColor = when (level) {
        "bad" -> CarColor.RED
        "warn" -> CarColor.YELLOW
        else -> CarColor.GREEN
    }
}
