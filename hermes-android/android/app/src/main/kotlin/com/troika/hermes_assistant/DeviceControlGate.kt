package com.troika.hermes_assistant

/**
 * Local half of an approved control session. The server opens a session after
 * the owner's approval; Stop on this phone is final for that session id.
 * No Android types here: the rules are checked on the JVM.
 */
class DeviceControlGate(private val clock: () -> Long = { System.nanoTime() / 1_000_000 }) {
    companion object {
        const val MAX_SESSION_MS = 600_000.0
        private val SESSION = Regex("[0-9a-f]{32}")
    }

    private val stopped = HashSet<String>()
    private var current = ""
    private var deadline = 0L

    val active: Boolean
        @Synchronized get() = current.isNotEmpty() && clock() < deadline

    /** Null when the command may run; otherwise the error code for the server. */
    @Synchronized
    fun admit(session: String, remainingMs: Double): String? {
        if (!SESSION.matches(session)) return "action_failed"
        if (session in stopped) return "stopped_by_user"
        if (session != current) {
            if (!(remainingMs >= 1)) return "session_expired"
            current = session
            deadline = clock() + minOf(remainingMs, MAX_SESSION_MS).toLong()
        }
        if (clock() >= deadline) {
            current = ""
            return "session_expired"
        }
        return null
    }

    @Synchronized
    fun allows(session: String): Boolean = session.isNotEmpty() && session == current && clock() < deadline

    /** The owner pressed Stop. */
    @Synchronized
    fun stop() {
        if (current.isEmpty()) return
        if (stopped.size >= 64) stopped.clear()
        stopped.add(current)
        current = ""
    }

    /** The assistant finished. */
    @Synchronized
    fun end(session: String) {
        if (session == current) current = ""
    }
}

/** One thing on the screen the assistant may read or act on. */
data class DeviceControlItem(
    val role: String,
    val text: String,
    val x: Int,
    val y: Int,
    val clickable: Boolean = false,
    val editable: Boolean = false,
    val checked: Boolean = false,
    val focused: Boolean = false,
    val secure: Boolean = false,
    val disabled: Boolean = false,
    val scrollable: Boolean = false,
    /** Index of the source node kept by the driver; never sent. */
    val source: Int = -1,
) {
    val interactive: Boolean get() = clickable || editable
}

object DeviceControlRules {
    const val MAX_ELEMENTS = 120
    private const val MAX_TEXT = 160
    const val HIDDEN = "[скрыто]"

    /** System screens Troika never operates: permission and install prompts. */
    private val BLOCKED_PACKAGES = setOf(
        "com.android.permissioncontroller", "com.google.android.permissioncontroller",
        "com.android.packageinstaller", "com.google.android.packageinstaller",
    )
    private val CARD = Regex("(?<!\\d)(?:\\d[ -]?){13,19}(?!\\d)")
    private val ONE_TIME_CODE = Regex(
        "(код|code|otp|пароль|password|cvv|cvc)\\D{0,24}\\d{4,8}(?!\\d)", RegexOption.IGNORE_CASE,
    )

    fun blocked(packageName: String?): Boolean = packageName in BLOCKED_PACKAGES

    fun role(className: String?, clickable: Boolean, editable: Boolean, checkable: Boolean): String {
        val name = className.orEmpty()
        return when {
            editable -> "input"
            name.endsWith("Switch") || name.endsWith("SwitchCompat") || name.endsWith("ToggleButton") -> "switch"
            checkable -> "checkbox"
            name.endsWith("Button") -> "button"
            name.endsWith("ImageView") && !clickable -> "image"
            clickable -> "item"
            else -> "text"
        }
    }

    /** Collapses whitespace, bounds the length and hides card numbers and one-time codes. */
    fun clean(value: CharSequence?): String {
        if (value.isNullOrEmpty()) return ""
        val text = value.toString().replace(Regex("[\\p{Cntrl}\\s]+"), " ").trim()
        if (text.isEmpty()) return ""
        if (CARD.containsMatchIn(text) || ONE_TIME_CODE.containsMatchIn(text)) return HIDDEN
        return if (text.length <= MAX_TEXT) text else text.substring(0, MAX_TEXT - 1).trimEnd() + "…"
    }

    /** Keeps what a person would act on first, then readable text, in reading order. */
    fun rank(found: List<DeviceControlItem>, limit: Int = MAX_ELEMENTS): Pair<List<DeviceControlItem>, Boolean> {
        val kept = (found.filter { it.interactive } + found.filterNot { it.interactive }).take(limit)
        return kept.sortedWith(compareBy({ it.y / 24 }, { it.x })) to (found.size > kept.size)
    }
}
