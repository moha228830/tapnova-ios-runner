# Tapnova iOS runner

This repository runs your Tapnova app's saved test scenarios on a real iOS Simulator, on GitHub's macOS machines, when you ask Tapnova to test on iPhone.

- Tapnova starts the workflow; do not start it by hand.
- It holds no secret: the job proves who it is to Tapnova with the identity token GitHub signs for it.
- Tapnova keeps the two files here up to date. Changes you make to them are replaced.
- It uses this account's GitHub Actions minutes (free and unlimited when the repository is public; macOS minutes count ten times in a private one).
