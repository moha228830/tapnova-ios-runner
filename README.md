# tapnova-ios-runner

Runs a Flutter app on a real iOS Simulator on a GitHub macOS runner and replays a saved test on it.

For now this holds only the measurement spike (`.github/workflows/spike.yml`, run by hand from the Actions tab): it builds the
sample app in `sample/` for the simulator, sets dark mode, large text and Arabic, reads the screen and taps by element name, and
writes how long each part took to the run's summary.

The replay approach follows ideas of [mobile-agent-testers](https://github.com/pierridotite/mobile-agent-testers) (MIT); taps and
screen reading use [AXe](https://github.com/cameroncooke/AXe).
