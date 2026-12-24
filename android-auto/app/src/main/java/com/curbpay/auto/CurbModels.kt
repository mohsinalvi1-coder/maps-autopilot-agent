package com.curbpay.auto

import org.json.JSONObject

data class CapInfo(
    val level: String, // "ok" | "warn" | "bad"
    val label: String,
    val warning: String,
)

data class CurbMeter(
    val postId: String,
    val zoneDigits: String,
    val streetAddress: String,
    val jurisdiction: String,
    val distanceMeters: Int,
    val lat: Double,
    val lng: Double,
    val cap: CapInfo,
)

data class PortalLink(
    val label: String,
    val url: String,
)

data class MetersResponse(
    val inSf: Boolean,
    val meters: List<CurbMeter>,
    val portalLinks: List<PortalLink>,
    val primaryUrl: String,
)

object CurbModels {
    const val DEFAULT_SERVER_URL = "https://errand-run-797451767882.us-east1.run.app"

    fun sanitizeHttpsUrl(raw: String?): String? {
        val trimmed = raw?.trim().orEmpty()
        return if (trimmed.startsWith("https://") && trimmed.length in 12..400 && !trimmed.contains(" ")) {
            trimmed
        } else {
            null
        }
    }

    fun normalizeServerUrl(raw: String?): String? {
        val cleaned = raw?.trim()?.trimEnd('/').orEmpty()
        return sanitizeHttpsUrl(cleaned)
    }

    fun parseMetersResponse(jsonText: String): MetersResponse {
        val root = JSONObject(jsonText)
        val inSf = root.optBoolean("in_sf", false)

        val meters = mutableListOf<CurbMeter>()
        val rawMeters = root.optJSONArray("meters")
        if (rawMeters != null) {
            for (i in 0 until rawMeters.length()) {
                val obj = rawMeters.optJSONObject(i) ?: continue
                val capObj = obj.optJSONObject("cap")
                meters += CurbMeter(
                    postId = obj.optString("post_id", ""),
                    zoneDigits = obj.optString("zone_digits", ""),
                    streetAddress = obj.optString("street_address", "San Francisco curb"),
                    jurisdiction = obj.optString("jurisdiction", "SFMTA"),
                    distanceMeters = obj.optInt("distance_meters", 0),
                    lat = obj.optDouble("lat", 0.0),
                    lng = obj.optDouble("lng", 0.0),
                    cap = CapInfo(
                        level = capObj?.optString("level", "ok") ?: "ok",
                        label = capObj?.optString("label", "Standard") ?: "Standard",
                        warning = capObj?.optString("warning", "") ?: "",
                    ),
                )
            }
        }

        val links = mutableListOf<PortalLink>()
        val portal = root.optJSONObject("portal")
        val rawLinks = portal?.optJSONArray("links")
        if (rawLinks != null) {
            for (i in 0 until rawLinks.length()) {
                val lk = rawLinks.optJSONObject(i) ?: continue
                val safeUrl = sanitizeHttpsUrl(lk.optString("url")) ?: continue
                links += PortalLink(
                    label = lk.optString("label", "Parking site"),
                    url = safeUrl,
                )
            }
        }

        val primary = sanitizeHttpsUrl(portal?.optString("primary_url"))
            ?: links.firstOrNull()?.url
            ?: DEFAULT_SERVER_URL

        return MetersResponse(
            inSf = inSf,
            meters = meters,
            portalLinks = links,
            primaryUrl = primary,
        )
    }

    fun buildPhoneHandoffUrl(serverUrl: String): String {
        val base = normalizeServerUrl(serverUrl) ?: DEFAULT_SERVER_URL
        return "$base/?auto=1"
    }
}
