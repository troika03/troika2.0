package com.troika.hermes_assistant

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.provider.DocumentsContract
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.io.IOException
import java.security.MessageDigest

/** The selected tree grant belongs to this device and account/project pair. */
class ProjectFolder(private val activity: Activity, messenger: BinaryMessenger) {
    private val prefs = activity.getSharedPreferences("project-trees", Activity.MODE_PRIVATE)
    private val requestCode = 7498
    private var pending: Pair<String, MethodChannel.Result>? = null

    init {
        MethodChannel(messenger, "troika/project-folder").setMethodCallHandler { call, result ->
            val key = call.argument<String>("key").orEmpty()
            if (!key.matches(Regex("[a-f0-9]{64}"))) {
                result.error("invalid_project", "Проект недоступен", null)
            } else when (call.method) {
                "choose" -> {
                    if (pending != null) {
                        result.error("busy", "Выбор папки уже открыт", null)
                    } else {
                        pending = key to result
                        try {
                            activity.startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).apply {
                                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION or
                                    Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
                            }, requestCode)
                        } catch (e: Exception) {
                            pending = null
                            result.error("picker", "Не удалось открыть выбор папки", null)
                        }
                    }
                }
                "reset" -> {
                    val tree = prefs.getString(key, null)
                    prefs.edit().remove(key).apply()
                    if (tree != null && tree !in prefs.all.values) {
                        try {
                            activity.contentResolver.releasePersistableUriPermission(Uri.parse(tree),
                                Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
                        } catch (_: SecurityException) { }
                    }
                    result.success(null)
                }
                "save" -> {
                    val tree = prefs.getString(key, null)
                    if (tree == null) result.success(null)
                    else kotlin.concurrent.thread {
                        try {
                            copy(Uri.parse(tree), call.arguments as Map<*, *>)
                            activity.runOnUiThread { result.success(null) }
                        } catch (e: Exception) {
                            activity.runOnUiThread { result.error("folder_unavailable", "Проверьте папку проекта и доступ к ней", null) }
                        }
                    }
                }
                else -> result.notImplemented()
            }
        }
    }

    fun selected(code: Int, status: Int, data: Intent?) {
        if (code != requestCode) return
        val (key, result) = pending ?: return
        pending = null
        val uri = data?.data
        if (status != Activity.RESULT_OK || uri == null) {
            result.success(false)
            return
        }
        try {
            activity.contentResolver.takePersistableUriPermission(uri,
                Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            check(prefs.edit().putString(key, uri.toString()).commit())
            result.success(true)
        } catch (e: Exception) {
            result.error("folder_permission", "Нет постоянного доступа к папке", null)
        }
    }

    @Synchronized private fun copy(tree: Uri, args: Map<*, *>) {
        val delivery = args["id"] as String
        require(delivery.matches(Regex("delivery_[a-f0-9]{32}")))
        val file = File(args["path"] as String).canonicalFile
        val local = File(activity.applicationInfo.dataDir, "app_flutter/troika_files").canonicalFile
        require(file.parentFile?.parentFile == local && file.nameWithoutExtension == delivery &&
            file.extension in setOf("pdf", "docx", "pptx", "zip"))
        val resolver = activity.contentResolver
        val rootId = DocumentsContract.getTreeDocumentId(tree)
        val root = DocumentsContract.buildDocumentUriUsingTree(tree, rootId)
        val children = DocumentsContract.buildChildDocumentsUriUsingTree(tree, rootId)
        val name = delivery + "-" + File(args["name"] as String).name
        val columns = arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID, DocumentsContract.Document.COLUMN_DISPLAY_NAME)
        val expected = args["digest"] as String
        fun verify(uri: Uri) {
            val digest = MessageDigest.getInstance("SHA-256")
            val input = resolver.openInputStream(uri) ?: throw IOException()
            input.use {
                val buffer = ByteArray(32768)
                var count = 0L
                while (true) {
                    val n = it.read(buffer)
                    if (n < 0) break
                    count += n
                    check(count <= file.length())
                    digest.update(buffer, 0, n)
                }
            }
            check(digest.digest().joinToString("") { "%02x".format(it) } == expected)
        }
        val cursor = resolver.query(children, columns, null, null, null) ?: throw IOException()
        cursor.use {
            while (it.moveToNext()) {
                if (it.getString(1) == name) {
                    verify(DocumentsContract.buildDocumentUriUsingTree(tree, it.getString(0)))
                    return
                }
            }
        }
        val target = DocumentsContract.createDocument(resolver, root, args["mime"] as String, name) ?: throw IOException()
        try {
            val output = resolver.openOutputStream(target) ?: throw IOException()
            output.use { out -> file.inputStream().use { it.copyTo(out) } }
            verify(target)
        } catch (e: Exception) {
            DocumentsContract.deleteDocument(resolver, target)
            throw e
        }
    }
}
