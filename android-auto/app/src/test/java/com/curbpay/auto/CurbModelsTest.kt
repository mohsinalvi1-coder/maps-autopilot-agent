package com.curbpay.auto

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CurbModelsTest {
    @Test
    fun parsesCurbMetersResponseAndFiltersUnsafeUrls() {
        val sample = """
            {
              "in_sf": true,
              "meters": [
                {
                  "post_id": "440-01240",
                  "zone_digits": "44001240",
                  "street_address": "124 Geary St",
                  "jurisdiction": "SFMTA",
                  "distance_meters": 52,
                  "lat": 37.7875,
                  "lng": -122.4066,
                  "cap": {
                    "level": "bad",
                    "label": "Red",
                    "warning": "Red cap - no stopping / tow-away zone."
                  }
                }
              ],
              "portal": {
                "primary_url": "https://hotspotparking.io/",
                "links": [
                  { "label": "Unsafe", "url": "javascript:alert(1)" },
                  { "label": "HotSpot", "url": "https://hotspotparking.io/" },
                  { "label": "ParkMobile", "url": "https://parkmobile.io/" }
                ]
              }
            }
        """.trimIndent()

        val parsed = CurbModels.parseMetersResponse(sample)
        assertTrue(parsed.inSf)
        assertEquals(1, parsed.meters.size)
        assertEquals("44001240", parsed.meters[0].zoneDigits)
        assertEquals("bad", parsed.meters[0].cap.level)
        assertEquals("Red", parsed.meters[0].cap.label)
        assertEquals(52, parsed.meters[0].distanceMeters)
        assertEquals("https://hotspotparking.io/", parsed.primaryUrl)
        assertEquals(listOf("HotSpot", "ParkMobile"), parsed.portalLinks.map { it.label })
    }

    @Test
    fun rejectsNonHttpsServerUrlsAndBuildsAutoHandoff() {
        assertNull(CurbModels.normalizeServerUrl("http://insecure.example.com"))
        assertNull(CurbModels.normalizeServerUrl("javascript:alert(1)"))
        assertEquals(
            "https://example.run.app/?auto=1",
            CurbModels.buildPhoneHandoffUrl("https://example.run.app/"),
        )
    }
}
