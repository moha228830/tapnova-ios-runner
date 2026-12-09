import 'dart:ui';
import 'package:flutter/material.dart';

void main() => runApp(const App());

class App extends StatelessWidget {
  const App({super.key});
  @override
  Widget build(BuildContext context) {
    final rtl = PlatformDispatcher.instance.locale.languageCode == 'ar';
    return MaterialApp(
        theme: ThemeData.light(),
        darkTheme: ThemeData.dark(),
        builder: (c, child) => Directionality(textDirection: rtl ? TextDirection.rtl : TextDirection.ltr, child: child!),
        home: const Home());
  }
}

class Home extends StatefulWidget {
  const Home({super.key});
  @override
  State<Home> createState() => _Home();
}

class _Home extends State<Home> {
  int n = 0;
  @override
  Widget build(BuildContext context) {
    final d = PlatformDispatcher.instance;
    return Scaffold(
        appBar: AppBar(title: const Text('Explore check')),
        body: Column(children: [
          Text('lang=${d.locale.languageCode} mode=${MediaQuery.platformBrightnessOf(context).name} dir=${Directionality.of(context).name}'),
          Text('scale=${MediaQuery.textScalerOf(context).scale(10) / 10}'),
          Text('Count: $n'),
          ElevatedButton(key: const Key('addButton'), onPressed: () => setState(() => n++), child: const Text('Add')),
          const TextField(decoration: InputDecoration(hintText: 'Type here')),
          Semantics(label: 'tiny', button: true, child: GestureDetector(onTap: () {}, child: Container(width: 20, height: 20, color: Colors.red))),
        ]));
  }
}
