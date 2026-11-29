<p align="center">
  <img src="assets/app_icon.png" width="96" alt="Duely icon: a white sun over green bluffs and a blue sky">
</p>

<h1 align="center">Duely</h1>

<p align="center">
  <b>Your real grades and everything due, on one page.</b><br>
  Free for students. Runs on your own computer.
</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-ready-1f6feb?style=flat-square">
  <img alt="Windows" src="https://img.shields.io/badge/Windows-beta-8957e5?style=flat-square">
  <img alt="Blackboard Ultra" src="https://img.shields.io/badge/Blackboard-Ultra-2da44e?style=flat-square">
  <img alt="Free for students" src="https://img.shields.io/badge/students-free-f0883e?style=flat-square">
</p>

<p align="center">
  <img src="docs/media/1-overview.jpg" width="900" alt="Duely overview: five classes with their real weighted grades">
</p>

<p align="center">
  <a href="https://github.com/sanjayshreeyans/duely/releases/latest/download/Duely.dmg"><b>⬇︎ Download for Mac</b></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/sanjayshreeyans/duely/releases/latest/download/DuelySetup.exe">Windows (beta)</a>
</p>

Blackboard shows you a grade per class, but only as good as the way each gradebook was set up,
and your deadlines are scattered across five courses, the syllabus PDFs and the announcements.
**Duely puts it all on one page**, worked out the way your syllabus actually says, and **taps you
on the shoulder** when a grade lands or something is due.

## Install

**Mac** (macOS 12 or later)
1. Download **[Duely.dmg](https://github.com/sanjayshreeyans/duely/releases/latest/download/Duely.dmg)**, open it and drag **Duely** into **Applications**.
2. Open Duely. The first time, macOS says it can't verify the app (Duely is free and not yet
   notarized by Apple): open **System Settings → Privacy & Security** and click **Open Anyway**.
   You only do this once.
3. Sign in to Blackboard the way you always do, pick your classes, and turn on alerts.

**Windows** (beta): download **[DuelySetup.exe](https://github.com/sanjayshreeyans/duely/releases/latest/download/DuelySetup.exe)**
and double-click it. If Windows says it protected your PC, click **More info → Run anyway**.
The dashboard works the same; menu bar alerts are Mac-only for now.

## Lives in your menu bar

<!-- SCREENSHOT: docs/media/9-menu-bar.png, the panel opened from the Duely icon -->

Duely sits quietly next to your clock. Click it to see:

- **The answer first:** "All caught up", or how many things are due in the next 24 hours.
- **Everything due in the next 3 days,** each with its time and class. Click one and it opens
  that assignment **in Blackboard**.
- **Your latest grades and announcements.**

It checks Blackboard **once an hour while your Mac is awake** and stays out of your way: no
windows pop up, ever.

## Alerts that answer the question

You don't have to open anything to know what happened:

| | |
|---|---|
| **92/100 (92%) on Project 6** <br> Programming II · new grade | Class grade now 93.4% A (was 92.8%). |
| **Lab 9: due today at 11:59 PM** <br> Digital Design · due soon | Not submitted yet · worth 25 points / 2.5% of your grade. |
| **Exam moved to Friday** <br> Discrete Math · announcement | The exam is now on Friday at 9 AM in the usual room. |

Click an alert to open that item in Blackboard.

## A look inside

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/media/2-graded-and-due.png" alt="What has been graded and what is due next">
      <p align="center"><b>What's been graded and what's due next</b></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/media/3-weighted.png" alt="Grades weighted by the syllabus categories">
      <p align="center"><b>Weighted the way your syllabus says</b></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/media/4-what-if.png" alt="What-if grades: change any score and see the effect">
      <p align="center"><b>See what any score would do to your grade</b></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/media/5-due-two-weeks.png" alt="Everything due in the next two weeks">
      <p align="center"><b>Everything due in the next two weeks</b></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/media/6-calendar.png" alt="Every deadline on one calendar">
      <p align="center"><b>Every deadline on one calendar</b></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/media/7-announcements.png" alt="Every announcement in one inbox; click a date to add it to your due list">
      <p align="center"><b>Every announcement in one inbox. Click a date to add it</b></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/media/10-add-your-own.png" alt="Add your own due items with the + on any day">
      <p align="center"><b>Add your own: a + on every day</b></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/media/11-alerts.png" alt="Alerts for new grades, deadlines and announcements">
      <p align="center"><b>Alerts that answer the question</b></p>
    </td>
  </tr>
</table>

<p align="center">
  <img src="docs/media/8-dark-mode.jpg" width="900" alt="Duely in dark mode">
  <br><b>Also in dark mode.</b>
</p>

## What it does

- **Real grades.** Each class is weighted by its syllabus categories, extra credit included,
  next to the number Blackboard shows, so you can see when they disagree.
- **Nothing slips.** Every assignment, quiz and exam with its due date in your time zone,
  including items that only appear in the syllabus.
- **What-if.** Change any score, or add a guess for work that isn't graded yet, and watch the
  grade move. Nothing is saved or sent anywhere.
- **One inbox.** Announcements and grader feedback from every course, newest first.
- **Hold to mark done** for work Blackboard can't confirm yet.
- **Add your own.** A lab report on paper, a study session, a club deadline: the + on any day, or
  click a date in an announcement. They show up everywhere Blackboard's work does.
- **Alerts** for new grades, work due within 24 hours and new announcements (Mac).

## Private by design

```mermaid
flowchart LR
    You(["You"]) -->|"sign in once, in a normal window"| Win["Duely's own browser window"]
    Win --> BB[("Blackboard")]
    App["Duely on your computer<br/>127.0.0.1 only"] -->|"reads your courses, as you"| BB
    App --> Page["Your dashboard"]
```

- Duely runs **only on your computer**. There is no Duely server, no account and no tracking.
- You sign in to Blackboard yourself, in a **normal browser window** that belongs to Duely.
  Duely never sees or stores your password. Your university's "stay signed in" lasts about
  3 months; after that you click **Log in** once.
- It **only reads**. It never submits, changes or posts anything.
- It is polite to Blackboard: about 50 small requests per check, at most 4 at a time, and it
  backs off when Blackboard asks it to.

## Updates

Duely updates itself from this repository's releases, quietly and safely:

- every release is **signed**, and an install refuses anything that isn't;
- the new version is checked and test-started **beside** the one you're using;
- a new release waits a day before installing by itself, and the previous version is kept to go back to.

## Status

Early beta, built and tested at the University of Arkansas (`learn.uark.edu`, Blackboard
Ultra). The Mac app is ready; Windows is in beta.

## Like it? Pass it on

Duely is free and made by a student. The best thank-you is telling a friend:
use **Share** in the menu bar (Messages, AirDrop, …), or send them this page.

Made by [@sanjayshreeyans](https://github.com/sanjayshreeyans) ·
[Connect on LinkedIn](https://www.linkedin.com/in/sanjay-shreeyans-javangula/)

## Not affiliated

Duely is an independent student project. It is not made, endorsed or supported by the
University of Arkansas, Anthology or Blackboard. "Blackboard" is a trademark of its owner.
