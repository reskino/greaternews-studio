@echo off
rem GreaterNews STORIES (Task Scheduler, every 30 min): each Facebook post that has gone live after its
rem review window, and still exists, is also posted as a Page story (at most 4 a day; never twice).
rem All steps live in scripts\publish_stories.py (log: content\stories.log).
cd /d C:\GreaterNews
C:\Users\Administrator\anaconda3\python.exe C:\GreaterNews\scripts\publish_stories.py >> C:\GreaterNews\content\stories-run.log 2>&1
