# Nazel: a full pass over the app's real features

Nazel (نازل) is an Arabic video and audio downloader. Every label in the app is
Arabic and the layout is right to left. Your job is to use it the way a person
would and report what breaks. A dead button, a wrong label, a crash and a
download that never starts are all findings. A screen that merely looks plain is
not.

Rules:
- Never sign in to anything, never pay, never type a real account, card or
  password. The only input the app needs is the test link below.
- Do not judge the Arabic wording; report only what is broken, missing or
  misleading (for example an English word left in an Arabic screen, or a button
  whose label does not match what it does).
- Every finding needs the numbered screenshot that shows it.

Test link (a public video file, no login, no cookies):
https://archive.org/download/BigBuckBunny_124/Content/big_buck_bunny_720p_surround.mp4

## What to do, in this order

1. Paste the link into the field at the top of the download screen and start the
   scan. Working: rows of qualities appear with Arabic labels and sizes. Broken:
   an error line, a spinner that never ends, or an empty list. Screenshot it.

2. Choose one video quality and start it. Working: the row appears on the
   downloads screen with a percentage that moves, and a notification shows the
   same job. Broken: the row stays at 0, shows "فشل" (failed), or shows a Java
   class name.

3. Pause it, wait a few seconds, then resume. Working: it stops and continues
   from where it stopped. Broken: the percentage jumps back to 0, the buttons do
   nothing, or the job disappears.

4. Force-stop the app (Settings, Apps, Nazel, Force stop, or the recent-apps
   swipe), then open it again. Working: the job is still listed and can be
   resumed or is already finished. Broken: the job is gone, or it restarts from
   zero.

5. When a download finishes, use all three buttons on the saved file:
   - open it in the player (المشغل): working means the video plays;
   - share it (مشاركة): working means the Android share sheet appears;
   - delete it (حذف): working means the row disappears and the file is gone.
   Each one that does nothing, shows an error, or opens the wrong thing is a
   finding with its screenshot.

6. Use the search inside the app (أو ابحث بالاسم). Search for a word, then open
   a result. Working: results appear and the app comes back to the download
   screen with the link filled in. Broken: an empty screen, an error, or a stuck
   spinner.

7. Settings: change the maximum number of parallel downloads, save, leave the
   screen and come back. Working: the value stuck. Then paste a short dummy text
   into the cookies box, save, and clear it again. Report what each button says.

8. Log export (مشاركة السجل in Settings). Working: the Android share sheet
   appears with a text file. If it fails instead, the report itself should
   appear on screen with a copy button; screenshot that screen and copy the
   text into your report. This is the app's own diagnostic, so a failure here is
   a finding of its own.

9. Startup. Time how long it takes from tapping the icon until the download
   screen accepts a link. If the shell appears but the screen stays unusable for
   more than about two seconds, report the number you counted and what was on
   screen meanwhile.

10. At the end, from a shell on the device, copy the app's own log out:
    adb shell run-as com.nazel.downloader cat files/nazel.log > results/nazel.log
    and also:
    adb shell run-as com.nazel.downloader ls -l files > results/nazel-files.txt
    Save both under results/ and say whether they worked. The log holds the
    timings and the real exception text, which is worth more than a screenshot.

## What to report

For each numbered step: worked, or broken with the screenshot number, the exact
Arabic text on screen, and the exception text when there is one. Do not summarise
a crash as "the app is slow". If a step could not be attempted at all, say why.

Also report, from the accessibility check on every screen you visit: controls
with no accessible name, and touch targets smaller than 48 dp. The app is Arabic
and right to left, so a control that is clipped or mirrored wrongly at the
largest text size is a finding.
