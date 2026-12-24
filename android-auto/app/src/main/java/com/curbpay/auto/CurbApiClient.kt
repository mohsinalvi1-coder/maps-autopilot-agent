package com.curbpay.auto

import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

sealed class ApiResult<out T> {
    data class Ok<T>(val value: T) : ApiResult<T>()
    data class Unauthorized(val message: String) : ApiResult<Nothing>()
    data class Error(val message: String) : ApiResult<Nothing>()
}

class CurbApiClient {
    fun fetchMeters(
        serverUrl: String,
        bearerToken: String,
        lat: Double,
        lng: Double,
    ): ApiResult<MetersResponse> {
        val base = CurbModels.normalizeServerUrl(serverUrl)
            ?: return ApiResult.Error("Server URL must start with https://.")
        if (bearerToken.isBlank()) {
            return ApiResult.Unauthorized("Open Curb Pay on your phone to add your sign-in token.")
        }

        val conn = (URL("$base/api/curb/meters").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            connectTimeout = 10_000
            readTimeout = 12_000
            doOutput = true
            setRequestProperty("Content-Type", "application/json")
            setRequestProperty("Authorization", "Bearer ${bearerToken.trim()}")
        }

        return try {
            val payload = JSONObject().put("lat", lat).put("lng", lng).toString()
            conn.outputStream.use { it.write(payload.toByteArray(Charsets.UTF_8)) }

            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()

            when (code) {
                in 200..299 -> ApiResult.Ok(CurbModels.parseMetersResponse(body))
                401 -> {
                    val msg = runCatching { JSONObject(body).optString("error") }.getOrNull()
                    ApiResult.Unauthorized(msg?.takeIf { it.isNotBlank() } ?: "Sign-in expired. Update token on your phone.")
                }
                else -> {
                    val msg = runCatching { JSONObject(body).optString("error") }.getOrNull()
                    ApiResult.Error(msg?.takeIf { it.isNotBlank() } ?: "Server returned HTTP $code.")
                }
            }
        } catch (exc: IOException) {
            ApiResult.Error("Couldn't reach Curb Pay: ${exc.message ?: "network error"}")
        } catch (exc: Exception) {
            ApiResult.Error("Unexpected response: ${exc.message ?: "parse error"}")
        } finally {
            conn.disconnect()
        }
    }
}
