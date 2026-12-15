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
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.drawable.Drawable
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Base64
import java.io.ByteArrayOutputStream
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
    private var schedules = emptyList<FocusSchedule>()
    private val usage = mutableMapOf<String, Int>()
    private val pending = JSONArray()
    private var lastObservedPackage: String? = null
    private val appMetadata = mutableMapOf<String, Pair<String, String?>>()
    private var lastMetadataPackage: String? = null
    private val lastMetadataAttempt = mutableMapOf<String, Long>()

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
            val observedPackage = foregroundApp(now, preferences)
            val screenOn = isScreenOn()
            val accessibilityEnabled = isBlockingAccessibilityEnabled()
            if (!preferences.contains("last_interaction")) {
                preferences.edit().putLong("last_interaction", now).apply()
            }
            val lastInteraction = preferences.getLong("last_interaction", now)
            val hasIdleSignal = accessibilityEnabled || Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
            val afk = !screenOn || (hasIdleSignal && now - lastInteraction >= 5 * 60 * 1000)
            val packageName = if (!afk) observedPackage else null
            val seconds = ((now - lastSample) / 1000).coerceIn(0, 86_400).toInt()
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

            enforceLimits(packageName)
            val server = preferences.getString("server", null) ?: return
            val token = preferences.getString("device_token", null) ?: return
            if (packageName != null &&
                packageName != lastMetadataPackage &&
                now - (lastMetadataAttempt[packageName] ?: 0L) >= 60_000
            ) {
                lastMetadataAttempt[packageName] = now
                if (syncAppMetadata(packageName, server, token)) {
                    lastMetadataPackage = packageName
                }
            }
            if (now - lastUpload >= 30_000 && pending.length() > 0) {
                ApiClient.post("$server/api/usage", JSONObject().put("records", copyPending()), token)
                pending.clear()
                lastUpload = now
            }
            if (now - lastConfig >= 60_000) {
                val config = ApiClient.get("$server/api/client/config", token)
                val array = config.getJSONArray("trackers")
                trackers = (0 until array.length())
                    .map { index -> array.getJSONObject(index) }
                    .filter { tracker -> tracker.optString("kind", "app") == "app" }
                    .map { tracker ->
                        Tracker(
                            tracker.getString("id"),
                            tracker.getString("name"),
                            tracker.getString("app_id"),
                            tracker.getInt("daily_limit_seconds"),
                            tracker.getInt("used_seconds"),
                            if (tracker.isNull("reminder_seconds")) null else tracker.getInt("reminder_seconds"),
                            tracker.optBoolean("enabled", true) && tracker.optBoolean("category_enabled", true)
                        )
                    }
                val scheduleArray = config.getJSONArray("schedules")
                schedules = (0 until scheduleArray.length()).map { index ->
                    val schedule = scheduleArray.getJSONObject(index)
                    val appIds = schedule.getJSONArray("app_ids")
                    val days = schedule.getJSONArray("days")
                    FocusSchedule(
                        schedule.getString("id"),
                        schedule.getString("name"),
                        (0 until appIds.length()).map { appIds.getString(it) }.toSet(),
                        (0 until days.length()).map { days.getInt(it) }.toSet(),
                        java.time.LocalTime.parse(schedule.getString("start_time")),
                        java.time.LocalTime.parse(schedule.getString("end_time"))
                    )
                }
                lastConfig = now
                usage.clear()
            }
        } catch (error: Exception) {
            android.util.Log.e("Timetrack", "Tracking or sync failed", error)
        }
    }

    private fun foregroundApp(now: Long, preferences: android.content.SharedPreferences): String? {
        val manager = getSystemService(USAGE_STATS_SERVICE) as UsageStatsManager
        val events = manager.queryEvents(lastUsageEventQuery, now)
        val event = UsageEvents.Event()
        var top = lastObservedPackage
        while (events.hasNextEvent()) {
            events.getNextEvent(event)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
                event.eventType == UsageEvents.Event.USER_INTERACTION
            ) {
                val lastInteraction = preferences.getLong("last_interaction", 0L)
                if (event.timeStamp > lastInteraction) {
                    preferences.edit().putLong("last_interaction", event.timeStamp).apply()
                }
            }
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
        val metadata = if (isAfk) null else appMetadataFor(appId)
        pending.put(
            JSONObject()
                .put("app_id", appId)
                .put("started_at", Instant.ofEpochMilli(startedAt).toString())
                .put("duration_seconds", seconds)
                .put("is_afk", isAfk)
                .apply { metadata?.let { put("display_name", it.first) } }
        )
    }

    private fun appMetadataFor(appId: String): Pair<String, String?> =
        appMetadata.getOrPut(appId) {
            try {
                val info = packageManager.getApplicationInfo(appId, 0)
                val label = packageManager.getApplicationLabel(info).toString()
                val drawable = packageManager.getApplicationIcon(info)
                label to drawableToDataUrl(drawable)
            } catch (error: Exception) {
                android.util.Log.w("Timetrack", "Could not read app metadata for $appId", error)
                appId to null
            }
        }

    private fun drawableToDataUrl(drawable: Drawable): String? {
        return try {
            val bitmap = Bitmap.createBitmap(96, 96, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(bitmap)
            drawable.setBounds(0, 0, canvas.width, canvas.height)
            drawable.draw(canvas)
            val output = ByteArrayOutputStream()
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, output)
            bitmap.recycle()
            "data:image/png;base64," + Base64.encodeToString(output.toByteArray(), Base64.NO_WRAP)
        } catch (error: Exception) {
            android.util.Log.w("Timetrack", "Could not encode app icon", error)
            null
        }
    }

    private fun syncAppMetadata(appId: String, server: String, token: String): Boolean {
        val metadata = appMetadataFor(appId)
        try {
            ApiClient.post(
                "$server/api/metadata",
                JSONObject()
                    .put("app_id", appId)
                    .put("display_name", metadata.first)
                    .apply { metadata.second?.let { put("icon_url", it) } },
                token
            )
            return true
        } catch (error: Exception) {
            android.util.Log.e("Timetrack", "App metadata sync failed for $appId", error)
            return false
        }
    }

    private fun enforceLimits(appId: String?) {
        val preferences = getSharedPreferences("timetrack", Context.MODE_PRIVATE)
        if (appId != null) {
            val appUsage = usage[appId] ?: 0
            val today = java.time.LocalDate.now().toString()
            trackers.filter { it.enabled && it.appId == appId }.forEach { tracker ->
                val reminderSeconds = tracker.reminderSeconds ?: return@forEach
                val reminderKey = "reminder_${tracker.id}_$today"
                if (tracker.usedSeconds + appUsage >= reminderSeconds &&
                    !preferences.getBoolean(reminderKey, false)
                ) {
                    showReminder(tracker, reminderSeconds)
                    preferences.edit().putBoolean(reminderKey, true).apply()
                }
            }
        }
        val blocked = trackers
            .filter { it.enabled && it.usedSeconds + (usage[it.appId] ?: 0) >= it.limitSeconds }
            .map { it.appId }
            .toMutableSet()
        val currentTime = java.time.LocalTime.now()
        schedules.filter { schedule ->
            schedule.appIds.any { scheduleIsActive(schedule, it, currentTime) }
        }.forEach { schedule -> blocked.addAll(schedule.appIds) }
        preferences.edit().putStringSet("blocked_apps", blocked).apply()
    }

    private fun scheduleIsActive(
        schedule: FocusSchedule,
        appId: String,
        currentTime: java.time.LocalTime
    ): Boolean {
        if (appId !in schedule.appIds) return false
        val today = java.time.LocalDate.now().dayOfWeek.value - 1
        val start = schedule.startTime
        val end = schedule.endTime
        return if (start < end) {
            today in schedule.days && !currentTime.isBefore(start) && currentTime.isBefore(end)
        } else if (!currentTime.isBefore(start)) {
            today in schedule.days
        } else {
            ((today + 6) % 7) in schedule.days && currentTime.isBefore(end)
        }
    }

    @Suppress("DEPRECATION")
    private fun showReminder(tracker: Tracker, reminderSeconds: Int) {
        val builder = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, "reminders")
        else Notification.Builder(this)
        val notification = builder
            .setContentTitle("Time to take a break")
            .setContentText("${tracker.name}: ${tracker.appId} has reached ${reminderSeconds / 60} minutes today.")
            .setSmallIcon(android.R.drawable.ic_menu_recent_history)
            .setAutoCancel(true)
            .build()
        getSystemService(NotificationManager::class.java).notify(tracker.id.hashCode(), notification)
    }

    private fun copyPending(): JSONArray {
        val copy = JSONArray()
        for (index in 0 until pending.length()) copy.put(pending.getJSONObject(index))
        return copy
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= 26) {
            val channel = NotificationChannel("tracking", "Timetrack", NotificationManager.IMPORTANCE_LOW)
            val reminders = NotificationChannel("reminders", "Usage reminders", NotificationManager.IMPORTANCE_DEFAULT)
            getSystemService(NotificationManager::class.java).createNotificationChannels(listOf(channel, reminders))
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

    private data class Tracker(
        val id: String,
        val name: String,
        val appId: String,
        val limitSeconds: Int,
        val usedSeconds: Int,
        val reminderSeconds: Int?,
        val enabled: Boolean
    )

    private data class FocusSchedule(
        val id: String,
        val name: String,
        val appIds: Set<String>,
        val days: Set<Int>,
        val startTime: java.time.LocalTime,
        val endTime: java.time.LocalTime
    )
}
