package com.timetrack.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.accessibilityservice.AccessibilityServiceInfo
import android.app.usage.UsageEvents
import android.app.usage.UsageStatsManager
import android.view.accessibility.AccessibilityManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset
import java.util.concurrent.Executors

class TrackingService : Service() {
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private var foregroundPackage: String? = null
    private var lastSample = System.currentTimeMillis()
    private var lastUpload = 0L
    private var lastConfig = 0L
    private var lastUsageEventQuery = System.currentTimeMillis() - 86_400_000L
    private var trackers = emptyList<Tracker>()
    private val usage = mutableMapOf<String, Int>()
    private val pending = JSONArray()
    private var lastObservedPackage: String? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        startForeground(1, notification())
        executor.scheduleAtFixedRate(::sample, 0, 5, java.util.concurrent.TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }

    private fun sample() {
        try {
            val now = System.currentTimeMillis()
            val utcDay = LocalDate.now(ZoneOffset.UTC).toString()
            val preferences = getSharedPreferences("timetrack", Context.MODE_PRIVATE)
            if (preferences.getString("limit_day", null) != utcDay) {
                preferences.edit().putString("limit_day", utcDay).putStringSet("blocked_apps", emptySet()).apply()
            }
            val screenOn = isScreenOn()
            val accessibilityEnabled = isBlockingAccessibilityEnabled()
            val lastInteraction = preferences.getLong("last_interaction", now)
            val afk = !screenOn || (accessibilityEnabled && now - lastInteraction >= 5 * 60 * 1000)
            val packageName = if (!afk) foregroundApp(now) else null
            val seconds = ((now - lastSample) / 1000).toInt().coerceIn(0, 10)
            val oldPackage = foregroundPackage
            if (oldPackage != null && oldPackage != packageName && seconds > 0) {
                addUsage(oldPackage, seconds, lastSample)
            } else if (oldPackage != null && seconds > 0) {
                addUsage(oldPackage, seconds, lastSample)
            } else if (afk && seconds > 0) {
                addUsage("__afk__", seconds, lastSample, isAfk = true)
            }
            foregroundPackage = packageName
            lastSample = now

            if (packageName != null) enforceLimits(packageName)
            val server = preferences.getString("server", null) ?: return
            val token = preferences.getString("device_token", null) ?: return
            if (now - lastUpload >= 30_000 && pending.length() > 0) {
                ApiClient.post("$server/api/usage", JSONObject().put("records", copyPending()), token)
                pending.clear()
                lastUpload = now
            }
            if (now - lastConfig >= 60_000) {
                val config = ApiClient.get("$server/api/client/config", token)
                val array = config.getJSONArray("trackers")
                trackers = (0 until array.length()).map { index ->
                    val tracker = array.getJSONObject(index)
                    Tracker(
                        tracker.getString("app_id"),
                        tracker.getInt("daily_limit_seconds"),
                        tracker.getInt("used_seconds")
                    )
                }
                lastConfig = now
                usage.clear()
            }
        } catch (error: Exception) {
            android.util.Log.e("Timetrack", "Tracking or sync failed", error)
        }
    }

    private fun foregroundApp(now: Long): String? {
        val manager = getSystemService(USAGE_STATS_SERVICE) as UsageStatsManager
        val events = manager.queryEvents(lastUsageEventQuery, now)
        val event = UsageEvents.Event()
        var top = lastObservedPackage
        while (events.hasNextEvent()) {
            events.getNextEvent(event)
            if (event.eventType == UsageEvents.Event.MOVE_TO_FOREGROUND ||
                (Build.VERSION.SDK_INT >= 29 && event.eventType == UsageEvents.Event.ACTIVITY_RESUMED)
            ) {
                top = event.packageName
            }
        }
        lastUsageEventQuery = now
        lastObservedPackage = top
        return top?.takeUnless { it == packageName }
    }

    private fun isScreenOn(): Boolean {
        val power = getSystemService(POWER_SERVICE) as PowerManager
        return power.isInteractive
    }

    private fun isBlockingAccessibilityEnabled(): Boolean {
        val manager = getSystemService(ACCESSIBILITY_SERVICE) as AccessibilityManager
        return manager.getEnabledAccessibilityServiceList(AccessibilityServiceInfo.FEEDBACK_ALL_MASK).any {
            it.resolveInfo?.serviceInfo?.let { service ->
                service.packageName == packageName && service.name.endsWith("BlockingAccessibilityService")
            } == true
        }
    }

    private fun addUsage(appId: String, seconds: Int, startedAt: Long, isAfk: Boolean = false) {
        if (!isAfk) usage[appId] = (usage[appId] ?: 0) + seconds
        pending.put(
            JSONObject()
                .put("app_id", appId)
                .put("started_at", Instant.ofEpochMilli(startedAt).toString())
                .put("duration_seconds", seconds)
                .put("is_afk", isAfk)
        )
    }

    private fun enforceLimits(appId: String) {
        val matchingTrackers = trackers.filter { it.appId == appId }
        if (matchingTrackers.isEmpty()) return
        val appUsage = usage[appId] ?: 0
        if (matchingTrackers.none { it.usedSeconds + appUsage >= it.limitSeconds }) return
        val preferences = getSharedPreferences("timetrack", Context.MODE_PRIVATE)
        val blocked = preferences.getStringSet("blocked_apps", emptySet()).orEmpty().toMutableSet()
        blocked.add(appId)
        preferences.edit().putStringSet("blocked_apps", blocked).apply()
    }

    private fun copyPending(): JSONArray {
        val copy = JSONArray()
        for (index in 0 until pending.length()) copy.put(pending.getJSONObject(index))
        return copy
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= 26) {
            val channel = NotificationChannel("tracking", "Timetrack", NotificationManager.IMPORTANCE_LOW)
            getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
        }
    }

    @Suppress("DEPRECATION")
    private fun notification(): Notification {
        val builder = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, "tracking")
        else Notification.Builder(this)
        return builder.setContentTitle("Timetrack is active")
            .setContentText("Tracking app usage and limits")
            .setSmallIcon(android.R.drawable.ic_menu_recent_history)
            .build()
    }

    private data class Tracker(val appId: String, val limitSeconds: Int, val usedSeconds: Int)
}
