package com.curbpay.auto

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity

/**
 * Minimal phone setup screen for the Android Auto companion:
 * configures the Curb Pay server URL and Firebase ID token, or launches the web app.
 */
class MainActivity : AppCompatActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val prefs = CurbPrefs(this)
        val pad = (16 * resources.displayMetrics.density).toInt()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad * 2, pad, pad)
        }

        val heading = TextView(this).apply {
            text = "Curb Pay for Android Auto"
            textSize = 20f
        }
        val hint = TextView(this).apply {
            text = "Connect to your Curb Pay server so your car screen can display nearby SF meters and cap-color warnings. Checkout always opens on your phone."
            setPadding(0, pad / 2, 0, pad)
        }
        val serverInput = EditText(this).apply {
            this.hint = "https://your-curb-pay-service.run.app"
            setText(prefs.serverUrl)
            isSingleLine = true
        }
        val tokenInput = EditText(this).apply {
            this.hint = "Firebase ID token (Bearer)"
            setText(prefs.idToken)
            isSingleLine = true
        }
        val saveBtn = Button(this).apply {
            text = "Save connection"
            setOnClickListener {
                val safe = CurbModels.normalizeServerUrl(serverInput.text.toString())
                if (safe == null) {
                    Toast.makeText(this@MainActivity, "Server URL must start with https://", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                prefs.serverUrl = safe
                prefs.idToken = tokenInput.text.toString()
                Toast.makeText(this@MainActivity, "Saved", Toast.LENGTH_SHORT).show()
            }
        }
        val openWebBtn = Button(this).apply {
            text = "Open Curb Pay web app"
            setOnClickListener {
                val url = CurbModels.buildPhoneHandoffUrl(prefs.serverUrl)
                startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            }
        }

        root.addView(heading)
        root.addView(hint)
        root.addView(serverInput)
        root.addView(tokenInput)
        root.addView(saveBtn)
        root.addView(openWebBtn)

        setContentView(ScrollView(this).apply { addView(root) })
    }
}
