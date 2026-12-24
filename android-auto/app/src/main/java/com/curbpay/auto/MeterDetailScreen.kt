package com.curbpay.auto

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.net.Uri
import android.os.Build
import androidx.car.app.CarContext
import androidx.car.app.CarToast
import androidx.car.app.Screen
import androidx.car.app.model.Action
import androidx.car.app.model.CarColor
import androidx.car.app.model.Pane
import androidx.car.app.model.PaneTemplate
import androidx.car.app.model.Row
import androidx.car.app.model.Template
import androidx.core.app.NotificationCompat

class MeterDetailScreen(
    carContext: CarContext,
    private val meter: CurbMeter,
    private val data: MetersResponse,
) : Screen(carContext) {

    private val prefs = CurbPrefs(carContext)

    override fun onGetTemplate(): Template {
        val zoneRow = Row.Builder()
            .setTitle("Zone ${meter.zoneDigits.ifBlank { meter.postId }}")
            .addText("${meter.streetAddress} \u00b7 ${meter.distanceMeters} m away")
            .build()

        val capText = meter.cap.warning.ifBlank { "${meter.cap.label} curb meter (${meter.jurisdiction})" }
        val capRow = Row.Builder()
            .setTitle("${meter.cap.label} cap")
            .addText(capText)
            .build()

        val payAction = Action.Builder()
            .setTitle("Pay on phone")
            .setBackgroundColor(if (meter.cap.level == "bad") CarColor.RED else CarColor.BLUE)
            .setOnClickListener { sendPhoneHandoffNotification() }
            .build()

        val pane = Pane.Builder()
            .addRow(zoneRow)
            .addRow(capRow)
            .addAction(payAction)
            .build()

        return PaneTemplate.Builder(pane)
            .setTitle(meter.postId.ifBlank { "Curb Meter" })
            .setHeaderAction(Action.BACK)
            .build()
    }

    private fun sendPhoneHandoffNotification() {
        val channelId = carContext.getString(R.string.notif_channel_id)
        val nm = carContext.getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nm.createNotificationChannel(
                NotificationChannel(
                    channelId,
                    carContext.getString(R.string.notif_channel_name),
                    NotificationManager.IMPORTANCE_HIGH,
                ).apply {
                    description = carContext.getString(R.string.notif_channel_desc)
                }
            )
        }

        val targetUrl = data.primaryUrl.ifBlank { CurbModels.buildPhoneHandoffUrl(prefs.serverUrl) }
        val openIntent = Intent(Intent.ACTION_VIEW, Uri.parse(targetUrl)).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        val pending = PendingIntent.getActivity(
            carContext,
            meter.zoneDigits.hashCode(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notification = NotificationCompat.Builder(carContext, channelId)
            .setSmallIcon(R.drawable.ic_curb_pay)
            .setContentTitle("Pay zone ${meter.zoneDigits.ifBlank { meter.postId }}")
            .setContentText(
                if (meter.cap.warning.isNotBlank()) meter.cap.warning
                else "${meter.streetAddress} — tap to open payment site"
            )
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pending)
            .build()

        runCatching { nm.notify(meter.postId.hashCode(), notification) }
        CarToast.makeText(carContext, "Notification sent to your phone.", CarToast.LENGTH_LONG).show()
    }
}
