package com.timetrack.app

import android.accessibilityservice.AccessibilityService
import android.view.accessibility.AccessibilityEvent
import android.widget.Toast

class BlockingAccessibilityService : AccessibilityService() {
    override fun onServiceConnected() {
        super.onServiceConnected()
        getSharedPreferences("timetrack", MODE_PRIVATE)
            .edit()
            .putLong("last_interaction", System.currentTimeMillis())
            .apply()
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        val appId = event?.packageName?.toString() ?: return
        if (appId == packageName) return
        if (event.eventType in setOf(
                AccessibilityEvent.TYPE_TOUCH_INTERACTION_START,
                AccessibilityEvent.TYPE_VIEW_CLICKED,
                AccessibilityEvent.TYPE_VIEW_SCROLLED,
                AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED,
                AccessibilityEvent.TYPE_VIEW_FOCUSED
            )
        ) {
            getSharedPreferences("timetrack", MODE_PRIVATE)
                .edit()
                .putLong("last_interaction", System.currentTimeMillis())
                .apply()
        }
        val blockedApps = getSharedPreferences("timetrack", MODE_PRIVATE)
            .getStringSet("blocked_apps", emptySet())
            .orEmpty()
        if (appId !in blockedApps) return

        Toast.makeText(this, "Daily Timetrack limit reached", Toast.LENGTH_SHORT).show()
        performGlobalAction(GLOBAL_ACTION_HOME)
    }

    override fun onInterrupt() = Unit
}
