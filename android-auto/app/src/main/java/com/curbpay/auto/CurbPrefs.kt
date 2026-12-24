package com.curbpay.auto

import android.content.Context

class CurbPrefs(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var serverUrl: String
        get() = CurbModels.normalizeServerUrl(prefs.getString(KEY_SERVER_URL, null))
            ?: CurbModels.DEFAULT_SERVER_URL
        set(value) {
            val safe = CurbModels.normalizeServerUrl(value) ?: CurbModels.DEFAULT_SERVER_URL
            prefs.edit().putString(KEY_SERVER_URL, safe).apply()
        }

    var idToken: String
        get() = prefs.getString(KEY_ID_TOKEN, "")?.trim().orEmpty()
        set(value) {
            prefs.edit().putString(KEY_ID_TOKEN, value.trim()).apply()
        }

    companion object {
        private const val PREFS_NAME = "curb_pay_auto"
        private const val KEY_SERVER_URL = "server_url"
        private const val KEY_ID_TOKEN = "firebase_id_token"
    }
}
