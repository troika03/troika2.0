import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter/services.dart';

import 'request_identity.dart';

class ProjectFolder {
  static const _channel = MethodChannel('troika/project-folder');

  static String _key(String id, TroikaRequestIdentity identity) => sha256
      .convert(utf8.encode('${identity.origin}\n${identity.owner}\n$id'))
      .toString();

  static Future<bool> choose(String projectId) async {
    final identity = TroikaRequestIdentity();
    final result = await _channel.invokeMethod<bool>('choose', {
      'key': _key(projectId, identity),
    });
    identity.check();
    return result == true;
  }

  static Future<void> reset(String projectId) async {
    final identity = TroikaRequestIdentity();
    await _channel.invokeMethod<void>('reset', {
      'key': _key(projectId, identity),
    });
    identity.check();
  }

  static Future<void> save(
    String projectId,
    File file,
    Map<String, dynamic> artifact,
    TroikaRequestIdentity identity,
  ) async {
    identity.check();
    await _channel.invokeMethod<void>('save', {
      'key': _key(projectId, identity),
      'path': file.path,
      'name': artifact['filename'],
      'id': artifact['id'],
      'digest': artifact['sha256'],
      'mime': artifact['mime_type'],
    });
  }
}
