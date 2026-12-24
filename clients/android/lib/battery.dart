import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

/// This device's battery: the tablet's (MainActivity, `agentsdeck/battery`)
/// or, in the panel app, the Mac's (`pmset -g batt`).
@immutable
class Battery {
  const Battery({
    required this.level,
    required this.charging,
    this.full = false,
    this.plugged = false,
    this.left,
  });

  final int level;
  final bool charging;
  final bool full;
  final bool plugged;

  /// Until empty (on battery) or until full (charging); null when unknown.
  final Duration? left;

  /// The panel's footer: "battery 82% · 12h left", "charging 64% · 1h20m", "battery 100% · plugged in".
  String get text {
    final t = left == null ? null : _dur(left!);
    if (full || (plugged && !charging && level >= 99)) {
      return 'battery $level% · plugged in';
    }
    if (charging) {
      return t == null ? 'charging $level%' : 'charging $level% · $t';
    }
    return t == null ? 'battery $level%' : 'battery $level% · $t left';
  }

  static String _dur(Duration d) {
    // Short enough for one line of the panel: whole hours from 3h up.
    final h = d.inHours, m = d.inMinutes % 60;
    if (h >= 3) return '${(d.inMinutes / 60).round()}h';
    if (h > 0) return m == 0 ? '${h}h' : '${h}h${m}m';
    return '${d.inMinutes < 1 ? 1 : d.inMinutes}m';
  }
}

class DeviceBattery {
  static const _channel = MethodChannel('agentsdeck/battery');

  final battery = ValueNotifier<Battery?>(null);

  /// Readings on battery since it was last unplugged, to tell the time left
  /// from how fast it drops when the hardware gives no current.
  final _samples = <(DateTime, int)>[];

  void start() {
    if (Platform.isWindows) return;
    unawaited(_read());
    Timer.periodic(const Duration(seconds: 30), (_) => _read());
  }

  Future<void> _read() async {
    try {
      battery.value = Platform.isMacOS ? await _mac() : await _android();
    } catch (e) {
      debugPrint('battery: $e');
    }
  }

  Future<Battery?> _android() async {
    final m = await _channel.invokeMapMethod<String, Object?>('read');
    if (m == null) return null;
    final level = (m['level'] as int?) ?? -1;
    if (level < 0) return null;
    final charging = m['charging'] == true;
    final full = m['full'] == true;
    final plugged = m['plugged'] == true;
    Duration? left;
    if (charging) {
      _samples.clear();
      final ms = (m['chargeMs'] as int?) ?? -1;
      if (ms > 0) left = Duration(milliseconds: ms);
    } else if (!plugged) {
      left =
          _fromCurrent(m['counter'] as int?, m['current'] as int?) ??
          _fromSlope(level);
    } else {
      _samples.clear();
    }
    return Battery(
      level: level,
      charging: charging,
      full: full,
      plugged: plugged,
      left: left,
    );
  }

  /// What's left in the battery over what it draws now. Some devices give
  /// mA/mAh instead of µA/µAh: the ratio is the same either way.
  Duration? _fromCurrent(int? counter, int? current) {
    if (counter == null || current == null || counter <= 0 || current == 0) {
      return null;
    }
    final hours = counter / current.abs();
    if (hours < 0.1 || hours > 200) return null; // nonsense readings
    return Duration(minutes: (hours * 60).round());
  }

  /// From how fast the level dropped since it was unplugged (at least 2
  /// points over 10 minutes).
  Duration? _fromSlope(int level) {
    final now = DateTime.now();
    if (_samples.isEmpty || _samples.last.$2 != level) {
      _samples.add((now, level));
    }
    if (_samples.length > 200) _samples.removeAt(0);
    final (t0, l0) = _samples.first;
    final drop = l0 - level;
    final mins = now.difference(t0).inMinutes;
    if (drop < 2 || mins < 10) return null;
    return Duration(minutes: (level * mins / drop).round());
  }

  /// ` -InternalBattery-0 (id=…)	82%; discharging; 5:12 remaining present: true`
  Future<Battery?> _mac() async {
    final r = await Process.run('/usr/bin/pmset', ['-g', 'batt']);
    final out = '${r.stdout}';
    final m =
        RegExp(r'(\d+)%;\s*([^;]+);\s*(\d+):(\d+) remaining').firstMatch(out) ??
        RegExp(r'(\d+)%;\s*([^;]+);').firstMatch(out);
    if (m == null) return null; // no battery (a desktop Mac)
    final level = int.parse(m.group(1)!);
    final state = m.group(2)!.trim();
    final onAc = out.contains("'AC Power'");
    Duration? left;
    if (m.groupCount >= 4 && m.group(3) != null) {
      left = Duration(
        hours: int.parse(m.group(3)!),
        minutes: int.parse(m.group(4)!),
      );
      // "0:00 remaining": macOS is still working it out.
      if (left == Duration.zero) left = null;
    }
    return Battery(
      level: level,
      charging: state == 'charging',
      full: state == 'charged',
      plugged: onAc,
      left: left,
    );
  }
}
