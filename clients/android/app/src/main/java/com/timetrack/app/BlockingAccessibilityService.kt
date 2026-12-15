package com.timetrack.app

import android.accessibilityservice.AccessibilityService
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.view.Gravity
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView

class BlockingAccessibilityService : AccessibilityService() {
    private var overlay: FrameLayout? = null
    private lateinit var windowManager: WindowManager

    override fun onServiceConnected() {
        super.onServiceConnected()
        windowManager = getSystemService(WINDOW_SERVICE) as WindowManager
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
                AccessibilityEvent.TYPE_GESTURE_DETECTION_START,
                AccessibilityEvent.TYPE_VIEW_CLICKED,
                AccessibilityEvent.TYPE_VIEW_LONG_CLICKED,
                AccessibilityEvent.TYPE_VIEW_SCROLLED,
                AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED,
                AccessibilityEvent.TYPE_VIEW_TEXT_SELECTION_CHANGED,
                AccessibilityEvent.TYPE_VIEW_SELECTED,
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
        if (appId in blockedApps) showBlockingOverlay(appId) else removeBlockingOverlay()
    }

    private fun showBlockingOverlay(appId: String) {
        if (overlay != null) return
        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.argb(235, 15, 16, 25))
            isClickable = true
            isFocusable = true
        }
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(48, 48, 48, 48)
            background = GradientDrawable().apply {
                setColor(Color.rgb(35, 36, 54))
                cornerRadius = 36f
            }
        }
        val title = TextView(this).apply {
            text = "Time is up"
            setTextColor(Color.WHITE)
            textSize = 26f
            typeface = Typeface.DEFAULT_BOLD
            gravity = Gravity.CENTER
        }
        val detail = TextView(this).apply {
            text = "$appId has reached its Timetrack limit."
            setTextColor(Color.LTGRAY)
            textSize = 16f
            gravity = Gravity.CENTER
            setPadding(0, 20, 0, 28)
        }
        val button = Button(this).apply {
            text = "Back to safety"
            setOnClickListener {
                removeBlockingOverlay()
                performGlobalAction(GLOBAL_ACTION_HOME)
            }
        }
        card.addView(title)
        card.addView(detail)
        card.addView(button)
        root.addView(
            card,
            FrameLayout.LayoutParams(
                (resources.displayMetrics.widthPixels * 0.88f).toInt(),
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER
            )
        )
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
        }
        try {
            windowManager.addView(root, params)
            overlay = root
        } catch (error: WindowManager.BadTokenException) {
            android.util.Log.e("Timetrack", "Could not show blocking overlay", error)
        }
    }

    private fun removeBlockingOverlay() {
        overlay?.let { view ->
            try {
                windowManager.removeView(view)
            } catch (error: IllegalArgumentException) {
                android.util.Log.w("Timetrack", "Blocking overlay was already removed", error)
            }
        }
        overlay = null
    }

    override fun onInterrupt() {
        removeBlockingOverlay()
    }

    override fun onDestroy() {
        removeBlockingOverlay()
        super.onDestroy()
    }
}
