package com.troika.hermes_assistant

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.PixelFormat
import android.graphics.Rect
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.DisplayMetrics
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.view.accessibility.AccessibilityNodeInfo
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Approved control of this phone: the assistant reads the screen as a list of
 * elements and taps, types and scrolls through the accessibility service.
 *
 * The owner approves a session on the server side; here the phone shows a
 * banner with Stop and a pointer for every action, keeps secure fields
 * private and never types into them. No frame is captured.
 */
object DeviceControl {
    private const val IDLE_MS = 90_000L
    private val gate = DeviceControlGate()
    private val lock = Any()
    private val main = Handler(Looper.getMainLooper())
    private var overlay: DeviceControlOverlay? = null
    private var screen: Screen? = null
    private val idle = Runnable { hide() }

    private class Stopped : RuntimeException()
    private class Screen(val packageName: String, val items: List<DeviceControlItem>, val nodes: List<AccessibilityNodeInfo>)

    fun handle(ctx: Context, params: JSONObject): JSONObject {
        synchronized(lock) {
            val session = params.optString("session")
            val op = params.optString("op")
            if (op == "stop") {
                gate.end(session)
                hide()
                return JSONObject().put("ok", true)
            }
            gate.admit(session, params.optDouble("remaining_ms", 0.0))?.let {
                if (!gate.active) hide()
                return fail(it)
            }
            val service = HermesAccessibilityService.instance
            if (service == null) {
                gate.end(session)
                return fail("accessibility_disabled")
            }
            show(service)
            return try {
                run(ctx, service, session, op, params)
            } catch (_: Stopped) {
                fail("stopped_by_user")
            } catch (_: Exception) {
                fail("action_failed")
            }
        }
    }

    /** The owner's Stop: final for the current session. */
    fun stopByOwner() {
        gate.stop()
        hide()
    }

    private fun run(ctx: Context, service: HermesAccessibilityService, session: String, op: String, params: JSONObject): JSONObject {
        when (op) {
            "look" -> return look(service)
            "wait" -> {
                pause(session, params.optInt("seconds", 1).coerceIn(1, 5) * 1000L)
                return look(service)
            }
            "open_app" -> {
                guard(session)
                val opened = PhoneCommandExecutor.execute(ctx, "open_app", JSONObject().put("app", params.optString("app")))
                if (!opened.optBoolean("ok")) return fail("app_not_found")
                pause(session, 1800)
                return look(service)
            }
        }
        // Every other operation changes something on the screen.
        if (DeviceControlRules.blocked(service.rootInActiveWindow?.packageName?.toString())) return fail("blocked_screen")
        return when (op) {
            "tap" -> tap(service, session, params)
            "type" -> type(service, session, params)
            "key" -> key(service, session, params.optString("key"))
            "scroll" -> scroll(service, session, params)
            else -> fail("action_failed")
        }
    }

    private fun look(service: HermesAccessibilityService): JSONObject {
        val root = service.rootInActiveWindow ?: return fail("screen_unavailable")
        val found = ArrayList<DeviceControlItem>()
        val nodes = ArrayList<AccessibilityNodeInfo>()
        val size = screenSize(service)
        collect(root, found, nodes, Rect(0, 0, size.first, size.second), insideClickable = false, depth = 0)
        val (kept, truncated) = DeviceControlRules.rank(found)
        val packageName = root.packageName?.toString().orEmpty()
        screen = Screen(packageName, kept, nodes)
        val elements = JSONArray()
        kept.forEachIndexed { index, item ->
            elements.put(JSONObject().apply {
                put("id", index + 1); put("role", item.role); put("x", item.x); put("y", item.y)
                // A secure field never reports its content.
                if (!item.secure && item.text.isNotEmpty()) put("text", item.text)
                if (item.clickable) put("clickable", true)
                if (item.editable) put("editable", true)
                if (item.checked) put("checked", true)
                if (item.focused) put("focused", true)
                if (item.secure) put("secure", true)
                if (item.disabled) put("disabled", true)
                if (item.scrollable) put("scrollable", true)
            })
        }
        val label = try {
            val pm = service.packageManager
            pm.getApplicationLabel(pm.getApplicationInfo(packageName, 0)).toString()
        } catch (_: Exception) { packageName }
        return JSONObject().put("ok", true).put("screen", JSONObject().apply {
            put("app", label); put("title", packageName); put("width", size.first); put("height", size.second)
            put("elements", elements)
            if (truncated) put("truncated", true)
        })
    }

    private fun collect(
        node: AccessibilityNodeInfo?, out: MutableList<DeviceControlItem>, nodes: MutableList<AccessibilityNodeInfo>,
        frame: Rect, insideClickable: Boolean, depth: Int,
    ) {
        if (node == null || depth > 40 || out.size >= 600 || !node.isVisibleToUser) return
        val bounds = Rect()
        node.getBoundsInScreen(bounds)
        val onScreen = bounds.intersect(frame) && bounds.width() > 2 && bounds.height() > 2
        val secure = node.isPassword
        val editable = node.isEditable || secure
        val clickable = node.isClickable || node.isCheckable || node.isLongClickable
        var text = if (secure) "" else DeviceControlRules.clean(node.text ?: node.contentDescription ?: hint(node))
        if (clickable && !editable && text.isEmpty()) text = inner(node, 0)
        if (onScreen && (editable || clickable || (!insideClickable && text.isNotEmpty()))) {
            nodes.add(node)
            out.add(DeviceControlItem(
                role = DeviceControlRules.role(node.className?.toString(), clickable, editable, node.isCheckable),
                text = text, x = bounds.centerX(), y = bounds.centerY(), clickable = clickable, editable = editable,
                checked = node.isCheckable && node.isChecked, focused = node.isFocused && editable, secure = secure,
                disabled = !node.isEnabled, scrollable = node.isScrollable, source = nodes.size - 1,
            ))
        }
        for (index in 0 until node.childCount) {
            collect(node.getChild(index), out, nodes, frame, insideClickable || (clickable && !editable), depth + 1)
        }
    }

    private fun hint(node: AccessibilityNodeInfo): CharSequence? =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) node.hintText else null

    /** A row or card usually carries its label in child text views. */
    private fun inner(node: AccessibilityNodeInfo, depth: Int): String {
        if (depth > 6) return ""
        val parts = ArrayList<String>()
        for (index in 0 until node.childCount) {
            val child = node.getChild(index) ?: continue
            if (child.isPassword || child.isClickable) continue
            val own = DeviceControlRules.clean(child.text ?: child.contentDescription)
            val value = if (own.isNotEmpty()) own else inner(child, depth + 1)
            if (value.isNotEmpty()) parts.add(value)
            if (parts.size >= 3) break
        }
        return DeviceControlRules.clean(parts.joinToString(" · "))
    }

    private class Target(val x: Int, val y: Int, val item: DeviceControlItem?, val node: AccessibilityNodeInfo?)

    /** Resolves an element id from the latest look, or a raw point. Null: the element is gone. */
    private fun locate(service: HermesAccessibilityService, params: JSONObject): Target? {
        if (!params.has("element")) return Target(params.optInt("x"), params.optInt("y"), null, null)
        val known = screen ?: return null
        val item = known.items.getOrNull(params.optInt("element") - 1) ?: return null
        val node = known.nodes.getOrNull(item.source) ?: return null
        // The app may have redrawn since the look; ids are valid for that screen only.
        if (service.rootInActiveWindow?.packageName?.toString() != known.packageName || !node.refresh()) return null
        val bounds = Rect()
        node.getBoundsInScreen(bounds)
        if (bounds.isEmpty) return null
        return Target(bounds.centerX(), bounds.centerY(), item, node)
    }

    private fun tap(service: HermesAccessibilityService, session: String, params: JSONObject): JSONObject {
        val target = locate(service, params) ?: return fail("element_not_found")
        val hold = params.optBoolean("hold")
        val twice = params.optBoolean("double")
        aim(session, target.x, target.y, if (hold) "Долгое нажатие" else "Нажатие")
        val path = Path().apply { moveTo(target.x.toFloat(), target.y.toFloat()) }
        val builder = GestureDescription.Builder()
            .addStroke(GestureDescription.StrokeDescription(path, 0, if (hold) 650 else 60))
        if (twice) builder.addStroke(GestureDescription.StrokeDescription(path, 160, 60))
        var done = gesture(service, builder.build())
        // Some views ignore injected touches; the accessibility action is the same press.
        if (!done && target.node != null && !hold) done = target.node.performAction(AccessibilityNodeInfo.ACTION_CLICK)
        if (!done) return fail("action_failed")
        pause(session, 800)
        return look(service)
    }

    private fun type(service: HermesAccessibilityService, session: String, params: JSONObject): JSONObject {
        val text = params.optString("text")
        if (text.isEmpty() || text.length > 2000) return fail("action_failed")
        val target = if (params.has("element")) locate(service, params) ?: return fail("element_not_found") else null
        val field = target?.node ?: service.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return fail("no_focused_input")
        // Never type into a password field, whoever focused it.
        if (field.isPassword) return fail("secure_field")
        if (!field.isEditable) return fail("no_focused_input")
        if (target != null) {
            aim(session, target.x, target.y, "Ввод")
            field.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
        }
        guard(session)
        val arguments = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text) }
        if (!field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, arguments)) return fail("action_failed")
        if (params.optBoolean("submit")) {
            pause(session, 150)
            enter(field)
        }
        pause(session, 500)
        return look(service)
    }

    private fun enter(field: AccessibilityNodeInfo): Boolean =
        Build.VERSION.SDK_INT >= Build.VERSION_CODES.R &&
            field.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)

    private fun key(service: HermesAccessibilityService, session: String, key: String): JSONObject {
        guard(session)
        val done = when (key) {
            "back" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_BACK)
            "home" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_HOME)
            "recents" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_RECENTS)
            "notifications" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_NOTIFICATIONS)
            "enter" -> service.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)?.let { enter(it) } ?: false
            "delete" -> {
                val field = service.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
                if (field == null || field.isPassword || !field.isEditable) false
                else {
                    val shorter = field.text?.toString().orEmpty().dropLast(1)
                    field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, Bundle().apply {
                        putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, shorter)
                    })
                }
            }
            else -> return fail("unsupported_key")
        }
        if (!done) return fail("action_failed")
        pause(session, 600)
        return look(service)
    }

    private fun scroll(service: HermesAccessibilityService, session: String, params: JSONObject): JSONObject {
        val direction = params.optString("direction")
        val target = if (params.has("element")) locate(service, params) ?: return fail("element_not_found") else null
        val (width, height) = screenSize(service)
        val area = Rect(0, 0, width, height)
        target?.node?.getBoundsInScreen(area)
        val cx = area.exactCenterX()
        val cy = area.exactCenterY()
        val dx = minOf(area.width() * 0.3f, width * 0.3f)
        val dy = minOf(area.height() * 0.3f, height * 0.25f)
        // "down" reveals content below: the finger moves up.
        val (fromX, fromY, toX, toY) = when (direction) {
            "down" -> listOf(cx, cy + dy, cx, cy - dy)
            "up" -> listOf(cx, cy - dy, cx, cy + dy)
            "right" -> listOf(cx + dx, cy, cx - dx, cy)
            "left" -> listOf(cx - dx, cy, cx + dx, cy)
            else -> return fail("action_failed")
        }
        aim(session, fromX.toInt(), fromY.toInt(), "Прокрутка")
        val path = Path().apply { moveTo(fromX, fromY); lineTo(toX, toY) }
        val swipe = GestureDescription.Builder().addStroke(GestureDescription.StrokeDescription(path, 0, 320)).build()
        if (!gesture(service, swipe)) return fail("action_failed")
        pause(session, 700)
        return look(service)
    }

    /** Dispatches a gesture with the banner untouchable, so a press never lands on Stop. */
    private fun gesture(service: HermesAccessibilityService, description: GestureDescription): Boolean {
        val latch = CountDownLatch(1)
        var completed = false
        // The flag must reach the window manager before the touch is injected;
        // otherwise the press lands on Stop when the target sits under the banner.
        overlay?.touchable(false)
        try {
            Thread.sleep(150)
            val accepted = service.dispatchGesture(description, object : AccessibilityService.GestureResultCallback() {
                override fun onCompleted(gestureDescription: GestureDescription?) { completed = true; latch.countDown() }
                override fun onCancelled(gestureDescription: GestureDescription?) { latch.countDown() }
            }, main)
            if (!accepted) return false
            latch.await(3, TimeUnit.SECONDS)
            return completed
        } finally {
            overlay?.touchable(true)
        }
    }

    private fun guard(session: String) {
        if (!gate.allows(session)) throw Stopped()
    }

    private fun pause(session: String, milliseconds: Long) {
        var waited = 0L
        while (waited < milliseconds) {
            guard(session)
            Thread.sleep(50)
            waited += 50
        }
        guard(session)
    }

    private fun aim(session: String, x: Int, y: Int, action: String) {
        guard(session)
        // Keep the target visible: the banner moves to the other edge when it covers the point.
        overlay?.avoid(x, y)
        overlay?.point(x, y, action)
        pause(session, 380)
    }

    private fun show(service: HermesAccessibilityService) {
        main.removeCallbacks(idle)
        main.postDelayed(idle, IDLE_MS)
        val current = overlay
        if (current != null && current.service === service) {
            current.show()
            return
        }
        current?.hide()
        overlay = DeviceControlOverlay(service, main) { stopByOwner() }.also { it.show() }
    }

    private fun hide() {
        screen = null
        main.removeCallbacks(idle)
        overlay?.hide()
    }

    private fun screenSize(service: HermesAccessibilityService): Pair<Int, Int> {
        val manager = service.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val bounds = manager.currentWindowMetrics.bounds
            Pair(bounds.width(), bounds.height())
        } else {
            val metrics = DisplayMetrics()
            @Suppress("DEPRECATION")
            manager.defaultDisplay.getRealMetrics(metrics)
            Pair(metrics.widthPixels, metrics.heightPixels)
        }
    }

    private fun fail(code: String): JSONObject = JSONObject().put("ok", false).put("error", code)
}

/**
 * What the owner sees while Troika controls the phone: a banner with Stop and
 * a pointer that moves to every action. Both are accessibility overlays, so no
 * extra permission is needed and they never appear in the screen list.
 */
internal class DeviceControlOverlay(
    val service: HermesAccessibilityService,
    private val main: Handler,
    private val onStop: () -> Unit,
) {
    private val manager = service.getSystemService(Context.WINDOW_SERVICE) as WindowManager
    private val density = service.resources.displayMetrics.density
    private var banner: View? = null
    private var pointer: PointerView? = null
    private var bannerParams: WindowManager.LayoutParams? = null

    private fun dp(value: Int): Int = (value * density).toInt()

    fun show() = main.post {
        if (banner != null) return@post
        val ink = 0xFF194D38.toInt()
        val row = LinearLayout(service).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = GradientDrawable().apply { setColor(ink); cornerRadius = dp(22).toFloat() }
            setPadding(dp(16), dp(6), dp(6), dp(6))
        }
        row.addView(TextView(service).apply {
            text = "Тройка управляет телефоном"
            setTextColor(0xFFFFFFFF.toInt())
            textSize = 14f
            typeface = Typeface.DEFAULT_BOLD
        })
        row.addView(TextView(service).apply {
            text = "Стоп"
            contentDescription = "Остановить управление"
            setTextColor(ink)
            textSize = 14f
            typeface = Typeface.DEFAULT_BOLD
            background = GradientDrawable().apply { setColor(0xFFFFFFFF.toInt()); cornerRadius = dp(16).toFloat() }
            setPadding(dp(16), dp(7), dp(16), dp(7))
            setOnClickListener { onStop() }
        }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            leftMargin = dp(12)
        })
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT, WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        ).apply { gravity = Gravity.TOP or Gravity.CENTER_HORIZONTAL; y = dp(36) }
        val dot = PointerView(service, density)
        val pointerParams = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT, WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT,
        )
        try {
            manager.addView(dot, pointerParams)
            manager.addView(row, params)
            banner = row; pointer = dot; bannerParams = params
        } catch (_: Exception) {
            // The service is going away; control stops with it.
        }
    }

    fun hide() = main.post {
        for (view in listOf(banner, pointer)) {
            if (view != null) try { manager.removeView(view) } catch (_: Exception) {}
        }
        banner = null; pointer = null; bannerParams = null
    }

    /** Runs [block] on the main thread and waits for it, so a following gesture sees its effect. */
    private fun onMain(block: () -> Unit) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            block()
            return
        }
        val done = CountDownLatch(1)
        main.post { try { block() } finally { done.countDown() } }
        done.await(1, TimeUnit.SECONDS)
    }

    fun touchable(enabled: Boolean) = onMain {
        val view = banner ?: return@onMain
        val params = bannerParams ?: return@onMain
        val flag = WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
        params.flags = if (enabled) params.flags and flag.inv() else params.flags or flag
        try { manager.updateViewLayout(view, params) } catch (_: Exception) {}
    }

    /** Moves the banner to the opposite edge when the point lies under it or right next to it. */
    fun avoid(x: Int, y: Int) = onMain {
        val view = banner ?: return@onMain
        val params = bannerParams ?: return@onMain
        if (view.width == 0) return@onMain
        val location = IntArray(2)
        view.getLocationOnScreen(location)
        val margin = dp(24)
        val covers = x in (location[0] - margin)..(location[0] + view.width + margin) &&
            y in (location[1] - margin)..(location[1] + view.height + margin)
        if (!covers) return@onMain
        val atTop = (params.gravity and Gravity.VERTICAL_GRAVITY_MASK) == Gravity.TOP
        params.gravity = (if (atTop) Gravity.BOTTOM else Gravity.TOP) or Gravity.CENTER_HORIZONTAL
        // Above the navigation bar and a typical message field when at the bottom.
        params.y = if (atTop) dp(120) else dp(36)
        try { manager.updateViewLayout(view, params) } catch (_: Exception) {}
    }

    fun point(x: Int, y: Int, action: String) = main.post { pointer?.moveTo(x.toFloat(), y.toFloat(), action) }
}

/** A dot with a ring and the action name, drawn where Troika acts. */
internal class PointerView(context: Context, private val density: Float) : View(context) {
    private val fill = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0xFF194D38.toInt() }
    private val edge = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFFFFFFFF.toInt(); style = Paint.Style.STROKE; strokeWidth = 2 * density
    }
    private val ring = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0x5545DA79; }
    private val badge = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0xFF194D38.toInt() }
    private val label = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFFFFFFFF.toInt(); textSize = 13 * density; typeface = Typeface.DEFAULT_BOLD
    }
    private var px = -1f
    private var py = -1f
    private var arrived = false
    private var action = ""
    private var animator: ValueAnimator? = null

    fun moveTo(x: Float, y: Float, name: String) {
        animator?.cancel()
        val fromX = if (px < 0) x + 60 * density else px
        val fromY = if (py < 0) y + 40 * density else py
        action = name
        arrived = false
        animator = ValueAnimator.ofFloat(0f, 1f).apply {
            duration = 260
            addUpdateListener {
                val t = it.animatedValue as Float
                px = fromX + (x - fromX) * t
                py = fromY + (y - fromY) * t
                arrived = t >= 1f
                invalidate()
            }
            start()
        }
    }

    override fun onDraw(canvas: Canvas) {
        if (px < 0) return
        if (arrived) canvas.drawCircle(px, py, 22 * density, ring)
        canvas.drawCircle(px, py, 9 * density, fill)
        canvas.drawCircle(px, py, 9 * density, edge)
        if (arrived && action.isNotEmpty()) {
            val width = label.measureText(action) + 16 * density
            val left = minOf(px + 16 * density, this.width - width - 4 * density).coerceAtLeast(4 * density)
            val top = py + 18 * density
            canvas.drawRoundRect(left, top, left + width, top + 24 * density, 6 * density, 6 * density, badge)
            canvas.drawText(action, left + 8 * density, top + 17 * density, label)
        }
    }
}
