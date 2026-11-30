# Changelog

## [1.13.21] - 2026-11-25 Beta Testers

### New Features
- Beta Tester permissions

### Improvements
- Better Component submission page
- Better link section on Post form
- Draft statistics defaults to Official Content only

### Bug Fixes
- Qualifiers use tier check instead of rank check because ranked players in RootELO don't always have a rank
- Users can always edit their rejected posts to resubmit even if they don't have any of their own posts
- Tournaments no longer auto close when the last scheduled match is played
- RDL import uses the new tournament id instead of getting the name from the API on first pass
- Emoji only displaynames now reliably fall back to username
- Qualifier pages now use RootElo's "updated_at" instead of the last pull from the API
- Bug fixes for the cleaning up deleted RDL games task

## [1.13.20] - 2026-11-23 Qualifiers

### New Features
- Qualifiers for upcoming events display players who have played at least one game in a specific system within a date range

### Improvements
- Maps now list a layout summary of the known elements of the map

## [1.13.19] - 2026-11-5 Grouping Bug Fixes

### New Features
- Add All button added to the manage stage players page (adds all the registered series players to that stage)
- New card to manage tournament byes

### Improvements
- Series byes are grouped together with clearer wording
- Creating threads and forum posts checks and sets the default archive duration. Falls back to 7 days if the call fails

### Bug Fixes
- Fixed naming of group members to not conflict
- Deleting the last stage or round from a series disables that structure
- Added confirm modals to skipping grouping
- Added undo option to manual grouping when nothing has been created

## [1.13.18] - 2026-10-27 Draft Statistics

### New Features
- Draft Statistics page

### Improvements
- About page always links to Woodland Warriors

### Bug Fixes
- Hidden stages and rounds should no longer become inactive
- Knaves captains are now saved on games auto-recorded from a box score

## [1.13.17] - 2026-10-25 Boxscore Houserules

### New Features
- Added House Rules to the Match API
- Scheduled games will now auto record from the Boxscore API if no errors are detected (was previously only available for LFG games)

### Improvements
- Improvements to the About page
- Players sharing Steam accounts should no longer lock boxscores from being submitted. Added an option to leave blank or assign player once
- Ask to confirm when closing lfg and scheduling polls
- Go to latest update button added to updates page

### Bug Fixes
- Updates page pagination fixed
- The "Save" button on Post edit/create pages now shows "Saving" with a spinner once clicked to show that it is loading
- Admin notification form also uses the spinner when sending user notifications
- Auto record boxscores now uses the correct game name and records fields not initially saved in the thread now

## [1.13.16] - 2026-10-23 Survey Integrations

### New Features
- Generate personal box score tokens to record standalone games that aren't linked to a Tournament or Series
- New Timezone type survey question that asks a user to update/confirm their timezone (limit one per survey)
- Improved General Availability question asks users to update/set their General Availability (limit one per survey)
- Support button added on the About page

### Improvements
- Tournament mods can now edit tournament surveys
- Creating threads for matches now ignores previously completed matches. Threads will only be created for unplayed matches that have no thread

## [1.13.15] - 2026-10-8 Multi-Kick-Clear

### New Features
- Host can now kick players from their LFG post if they are unresponsive
- Schedule Poll now has an option to vote between multiple times

### Improvements
- Unselected captain now shows on game detail page
- Player's submissions tab is now private

### Bug Fixes
- Clearing a game's scheduled time no longer closes open polls. Scheduling or rescheduling a game still closes open polls as intended
- The cancelled schedule message no longer has the relative time to make the message easier to read

## [1.13.14] - 2026-10-4 Hoot 4 Refinements

### New Features
- Series match analytics page for moderators to see an overview of the scheduled and completed games in the series
- Choose where to open Discord links when not on mobile. Preference can be changed per browser on the settings page

### Improvements
- Removed MatchSeries name field (unused)
- Renamed Weekly Availability to Day by Day
- Added direct urls for matches to scroll and highlight the match

### Bug Fixes
- Arrow buttons on availability weeks no longer stay hovered after clicking
- Count of Discord threads that will be created now updates as matches are created or deleted
- Removed auto archive value for threads that was causing threads to be hidden after 24 hours

## [1.13.13] - 2026-10-2 Hoot 4 Improvements

### New Features
- New Series Compare Availability page for Series moderators to compare start times between selected players in the series

### Improvements
- Game threads now receive a message that pings the players and match mod when the game is scheduled
- /schedule set now directly sets the time of the match instead of polling
- /schedule poll now contains the polling features from the old /schedule set command
- Added field to Series Automation to allow users to individually schedule match times or require moderator confirmation
- Timezone line moved to subtext and timezone field help text reworded to be clearer
- Improved the message text for closed schedule set requests
- Match moderator is now pinged when a user needs approval for a /schedule set command
- Schedule set sends a message to the schedules channel to show that the time is awaiting approval
- Existing scheduled games now show as 4 hour blocks on the availability compare page
- Condensed and simplified the schedule poll message after confirmation

### Bug Fixes
- The scheduling command now uses can_schedule instead of piggybacking on the can_record method. Users can now use /schedule as long as they are on the roster or a moderator
- Schedule clear now always displays the correct suggestions when no time exists
- Removed duplicate pings when scheduling games with /schedule set
- Cleared match times are announced in the schedule channel
- Saving availability in a 30-minute timezone no longer shifts the availability down
- Group availability calendars no longer appear blank for players in half-hour and 45-minute timezones

### Breaking Changes
- The "/schedule set" command has now been split into two commands "/schedule set" and "/schedule poll" with the poll subcommand retaining most of the functionality from the old set command. Each will need to be whitelisted before becoming available

## [1.13.12] - 2026-9-30 Roster Commands

### New Features
- New /join command for joining a game as a player or moderator
- New /leave command for removing yourself from a game
- Auto submit games from TTS boxscore (beta)

### Bug Fixes
- Deleting a game lets its thread get a new boxscore token

## [1.13.11] - 2026-9-23 Boxscore and LFG Refinements

### New Features
- Added "/boxscore paste" command to directly paste in a boxscore's json string
- Added the ability to paste json as text directly into the Record Game page using the Import Json button. Works the same as selecting a .json file

### Improvements
- LFG message now explains that a thread will be created automatically on game start
- LFG buttons: Removed "Notify" added "Start" because notify is not a core feature but start is critical
- Added instruction method for when boxscore token fails due to unrecognized thread
- Better box score message layout

### Bug Fixes
- Survey responses using "other" and a write in response now display correctly on CSV export
- Boxscores added from a file or json string now include the record link

## [1.13.10] - 2026-9-20 Boxscore Bugs

### New Features
- Added ping_role to /lfg command. Default to 'Yes'. If 'No' the role will not be pinged

### Improvements
- Removed slug matching to Steam name to reduce chances of a player getting automatically assigned incorrectly
- Home page uses theme color for lifecycle nodes

### Bug Fixes
- Compare Availability now updates each player's hour count when switching weeks instead of showing the count from whichever week the page first loaded on
- Compare Availability now only shows "none" and disables a player's checkbox if they have never set any availability - a player with availability set for other weeks now shows "0h" for a week they haven't filled in, and stays selectable
- Boxscores for match games now alert roster mismatches in discord instead of erroring on the API
- The record link sent with a boxscore for a match now shows the correct link
- The player list on /lfg and /schedule posts now shows the name you go by in that server
- LFG threads created by a user are now linked the same as if the bot had created them
- "Playing the Faction" text on Forge faction backs will scale down in size to no longer overflow off the page

## [1.13.9] - 2026-9-18 Halloween & Kickoff Messages

### New Features
- Halloween theme images by tinthefoil, redzeraus and xluevi
- Match threads can now have a customized kickoff message. Kickoff messages for scheduled games and lfg games can reference {record_link}, {availability_link}, and {rules_link}.

### Improvements
- Standardized series overview urls
- Added reminder window for schedule reminder messages so that unnecessary reminders are not sent
- /card and /law are now subcommands of /lookup (/lookup card, /lookup law), to match the other component lookups
- /boxscore token now posts a public message in the thread announcing a token was generated, so other players know one exists
- Added "Manage Guilds" card to the settings page
- /availability now lists which players still need to fill in their availability

### Bug Fixes
- Selecting a time for the first time in Weekly Availability clears the general availability styling to show that it will not be used
- Fixed meta title for Compare Availability page
- Boxscores that needed player confirmation now include the record link upon completion

## [1.13.8] - 2026-9-16 Better Notifications and Schedules

### New Features
- You can now set up multiple reminders via the Databot for scheduled games
- New version of /lfg with edit description button
- Customize your availability by week 
- Choose to display your timezone when comparing availability (set from the manage availability page)
- Compare Availability now uses week by week availability
- Schedule change messages now sent to Discord thread when available

### Improvements
- Player count and roster errors from TTS boxscore upload are passed to Discord instead of blocking the upload
- Improved the #results message to link to thre game thread when possible
- LFG Posts can now be cancelled by guild moderators
- Clicking a selected time in Compare Availability deselects that time block
- Markdown added to Series and Survey descriptions
- Compare availability has fixed heights for Legend and Player sections

### Bug Fixes
- Subscribing to a scheduling poll now notifies on every new "Yes" answer instead of just poll close.
- Removed "suggested by X" line as it duplicated info from the message author
- Notifications for closed polls were occasionally showing the incorrect end status
- New box score upload replaces Hirelings and Landmarks instead of adding to them

## [1.13.7] - 2026-9-10 Brazen Bot Bugs

### New Features
- A guild linked Tournament can now send reminder messages through discord. Setup under the manage guild page by guild moderators
- /timestamp command split out from /schedule set. The timestamp command simply displays the time with the timestamp for easy copying
- /lfg now has a title field that is used as the embed title, thread title and game nickname
- You can now restrict an LFG Role to a specific channel. If used in another channel the user will see a private message linking to the correct channel.

### Improvements
- Better banner message for prefilled matches
- Better validation for Woodland Warriors urls
- Clearer wording on /schedule set. "Poll" is reworded to "Suggest"
- Suggesting a time pings the players
- /lfg's host only actions now give a hint to press "Join"
- Match mods are now included in scheduled reminder messages
- Made /timestamp message simpler
- Scheduling message links to game's thread

### Bug Fixes
- js was breaking due to auto filling box score to game form
- Empty seats were filling incorrectly on prefilled game forms. players were filled when they shouldn't be and other data was not filled when it was available
- Alert for forge submitted factions didn't link to submission queue
- Closed polls no longer say the time was rejected if there was no roster to compare to
- Editing a match no longer kills open schedule polls
- Games recorded from an LFG thread will no longer have blank discarded captain fields
- Games recorded from a Match thread or LFG thread will no longer seat players in an order if there is no established order.

## [1.13.6] - 2026-9-8 Box Score API & Availability

### New Features
- added ability to link SteamID to profile for future boxscore matching
- Tabletop Simulator objects can now upload a box score straight to the site
- /boxscore token gives you a one-time code to paste into the TTS uploader (expires in 6 hours, works once, for that game only)
- a TTS upload that doesn't match the game posts Confirm/Cancel in the thread, so problems get sorted in Discord instead of in TTS
- any player in the game, the host, or a moderator can answer that prompt — not just whoever uploaded
- Try Again button re-checks players after someone links their Steam account, so a missing player can be fixed without re-uploading
- set your weekly availability on your profile settings page
- availability grid lets you click to mark the hours you are free, and click a day or hour label to toggle a whole column or row
- times are shown in your own timezone, which you can change on the page and is saved to your profile
- tournament grouping now uses the availability from your profile, so players added by hand can be grouped without taking a survey
- answering an availability survey saves your availability for that tournament, and you can go back and change it any time
- if you set availability for a specific tournament it is used for that tournament, otherwise your general availability is used
- calendar button on a match opens a page showing every player's availability side by side, so you can find a time that works
- new /availability command posts a link comparing when this game's players are free — works in an /lfg thread, no tournament needed
- /schedule clear removes the scheduled time, and asks which game you mean when a series has more than one scheduled
- a box score naming a new player now asks who they are, with a dropdown of the players in the game
- a box score upload is no longer lost when canceled, expired, or has a seating change. It is kept so you can restore it
- /boxscore token now offers to restore an unfinished upload, so you don't have to re-export from Tabletop Simulator

### Improvements
- lookup commands condensed into subcommands of /lookup
- /boxscore now warns if data will be overwritten or if players can't be found
- /boxscore is now /boxscore upload (adding a file works the same, the command just moved under a subcommand)
- Databot page lists /lookup, /link and /boxscore as single commands instead of one row per subcommand
- an unanswered box score prompt pings the players before it expires, then closes itself instead of leaving a dead button in the thread
- editing your availability now affects grouping right away instead of waiting for the survey to be synced again
- /schedule is now /schedule set (setting a time works the same, the command just moved under a subcommand). Clearing a time is its own /schedule clear instead of running /schedule with the time left blank
- opening a player availability link you can't view now explains who can see it, instead of showing a permission error page
- box scores now match players by Steam account before falling back to their name, so a renamed Discord account no longer breaks matching — and two players with similar names can't be mixed up
- linking your Steam account clears any earlier guess about that account, including one saved against someone else's profile
- /upcoming now shows the next game for the thread or guild it's used in if no arguments are provided
- a box score confirmation now updates the message you're looking at as you answer it, instead of leaving the old buttons behind and posting a new prompt
- box score prompts say who they're waiting on more clearly, and only suggest /link steam on servers where that command is turned on, otherwise they point at your settings page
- a box score uploaded from Tabletop Simulator now pings whoever generated the token
- a box score prompt from a token is now answered by the person who owns the token, plus the host and moderators, and the reminder pings them instead of everyone in the game
- continuing past an unmatched player now keeps the name the file gave them and adds "(not linked)", instead of leaving the seat blank

### Bug Fixes
- recording a game from a box score now selects the winner, including a dominance or coalition win, the starting leader, coalition, undrafted faction, vagabond and captains
- anything a box score names (faction, vagabond, captain, landmark, hireling, house rule) is now offered and preselected, even if nobody rolled it in the thread first
- a box score uploaded to a match thread is now checked against the match roster, so a file with the wrong players is refused with an explanation instead of producing a game that can't be saved
- fixed string bug on /record where base url returned no url
- fixed title on /schedule saying "Not Scheduled" when all players confirmed in LFG
- /schedule clear in a plain text channel now says the command needs a thread, instead of talking about a thread that isn't there
- /schedule clear in a thread with no game now points at /schedule set, instead of an option that no longer exists
- closing a schedule poll now says how many confirmed ("Closed by @Name — 3 of 5 confirmed") instead of claiming it closed before everyone responded, which wasn't true in a channel with no roster to answer
- faction sheet backs with a very pale faction colour no longer render near-invisible attribute bars and piece shapes. The colour is deepened to BACK_INK_MIN_CONTRAST, just enough to show against the lightened background, and any faction that already reads clearly is untouched
- box score seats now follow the turn order in the file instead of the order the players happen to be listed in, so the seating and the score grid can no longer disagree
- a box score whose turn orders aren't 1 to N (a duplicate, a gap, or a player missing one) is now refused with a note saying what's wrong, instead of being seated by guesswork
- a Tabletop Simulator upload now requires a Steam ID for every player, since that's how it identifies who was at the table
- recording a game from a match thread now seats players in the order the game was actually played, taken from /seating, /adset or the box score, instead of the order players were added to the match
- a box score with more players than the match seats now shows the extra player as their own row on the record form instead of quietly dropping them. Add the missing player from the Match page to fill it in
- the message after a box score is added now lists each seat with its faction and score, matching the confirmation you just approved
- recording a match game now fills in the scores from the box score
- a box score seat whose player couldn't be identified now still fills in the faction it played when you record the match, instead of leaving that row blank
- answering a box score's "who is this player?" prompt no longer puts the same person in two seats. Choosing someone taught the site their Steam ID, which then matched a second seat as well
- skipping one of those prompts now leaves that seat empty, instead of filling it in anyway from the name in the file
- each dropdown in that prompt is now numbered and lists the player it belongs to, and only lists the players on the page you're looking at
- the choices in that dropdown now read "MrMirz is MrMirz" rather than just "MrMirz", so once you've picked someone the dropdown still shows which player from the box score it was asking about
- Vagabond allowed to have coalition partner when importing boxscore json
- Continue on a box score warning now re-checks the roster instead of only the seating, so an unexpected player is no longer missed
- the group availability calendar button now shows up on the matches pages, where it never appeared before
- submitting a survey response no longer overwrites other players' availability
- tapping an hour on the availability page now reliably toggles it on phones instead of sometimes doing nothing
- availability grids can now be scrolled sideways on a phone, so the later days in the week are visible. On mobile a tap toggles and a swipe scrolls, while click-and-drag still works with a computer
- the availability comparison and survey results grids could not be scrolled on mobile
- answering a weekly availability question in a survey now actually saves the hours you picked
- the availability calendar button no longer disappears from a match after you edit it
- /boxscore upload and /boxscore token are again limited to the players in the game, its host and moderators — since /boxscore gained subcommands anyone in the thread could use them
- move notification dismissal bug fixes (hopefully it's reliable now)
- bug where availability questions were not converting correctly from survey response to player schedule 
- /boxscore subcommands can now be whitelisted separately
- /availability now properly matches to non lfg thread
- box scores now match player names regardless of capitalisation, so a file naming "MrMirz" finds the same player as "mrmirz"
- fixed a box score with more than four unmatched players silently skipping everyone past the first page
- someone who isn't in the game can no longer answer a box score prompt on a thread whose players haven't been set yet
- restoring a box score now posts the prompt in the thread instead of a private message only you could see, so the host and moderators can answer it too


## [1.13.5] - 2026-9-1 September Forever

### New Features
- /schedule now offers a choice between Poll and Suggest (or Set Time) every time it's used
- /schedule polls have Yes, No, Notify and Close buttons and show responses in columns
- /schedule polls close on their own once everyone on the roster has answered
- Notify subscribers are messaged when someone confirms and when a poll closes
- a match poll that everyone confirms sets the scheduled time, whether or not the series requires confirmation
- /adset command combines seating, draft and picking factions into one command message
- series moderators can now link or unlink games to the bracket
- import json button on game page
- /boxscore command to upload box score to the game thread for later recording

### Improvements
- matches are now sorted in this order: scheduled > unscheduled > complete
- a "No" on a match no longer cancels the whole proposal — everyone still gets to answer
- /schedule messages now show who suggested the time as the message author
- /lfg no longer starts a thread with only 1 player
- /lfg messages subscribed users when game is cancelled
- /lfg does not ping role when used inside threads
- /lfg claims the thread it is used in when possible
- /lfg does not claim a thread if the role specified belongs to a different forum channel (you can't create a forum specific game outside of that forum)
- hid confusing survey choice to send results to tournament or first stage when tournament doesn't use stages
- match pages now display more matches per line on wider screens
- moved Databot to its own app in the repo out of the gatehouse

### Bug Fixes
- fixed login bug where user could get stuck updating guilds forever
- Undrafted faction is listed as its own line after /pick
- person who suggests a time is automatically marked as a Yes response in /schedule

## [1.13.4] - 2026-8-31 Bot Evolution

### New Features
- elo systems now have Games and Details tabs alongside the leaderboard
- elo system name on a series' ELO Ranking tab now links to the full system
- series can now reorganize tabs and any tab can be hidden
- added elo ranking as an optional tab to series
- can now link LFG Roles to tournaments within the same guild
- /rename lets the host rename an LFG Thread
- /seating gives you player order for the players in the thread
- /pick lets you assign factions for each player or let them choose for themselves
- /record command to generate link for recording game
- recording from an lfg thread helps pre-build the game form
- games linked to a match thread or lfg thread post results automatically to the thread (if bot is guild member)
- new tabs on elo system home pages for games and details
- added results_channel, schedule_channel and game_threads_channel to Tournaments for organization automation. Can only be set and edited by a guild moderator
- added button to create threads for series matches

### Improvements
- /random commands now have option to include fan content
- /schedule prompts for timezone if none was provided and the user does not already have a set timezone
- /schedule now proposes a time for every player in the game to confirm before it is scheduled
- new models to store lfg data to help with the /record command
- lfg thread is now named with the LFGRole description if no description was given
- /help has an lfg option to explain how lfg works
- /schedule can now take time by itself (4pm) or weekday and time (friday 4pm)
- cleaner /law header
- refresh button on guild manage page
- Polish added to the Forge (thanks to Blichew)

### Bug Fixes
- create game threads failed on forums that require a tag
- test matches are no longer counted as elo-eligible: the api/games `elo_system` filter and the `elo_systems` field used to include them even though the rating engine skipped them, so the API could show a system for a game it would never rate (the filter now returns the correct games)
- inactive stages don't error out on creation
- fixed suspected bug where users logging in for the first time would be denied a restricted page even if they should have permission
- fixed forge faction duplication bug where button did not trigger
- new user profiles failed to save avatar correctly
- fixed possible error where following the manage guild commands link from /help could 404 if the guild was not registered previously
- moved forge feedback to the feedback category and out of the forge activity category
- Databot info page shows meta tags now

## [1.13.3] - 2026-8-21 Post Spain Updates

### New Features
- new /schedule command to schedule games. Must be used in a thread and the server needs to be linked to the series.
- French Law of Rootbotics added
- framework for draft pool selection data and analysis 
- New Elo Leaderboard page

### Improvements
- added time field to game form
- lfg role management now uses modals for better user experience
- /draft can now seat players when used within an lfg thread
- added player_name to MatchAPI
- added a select all button to the Databot commands form

### Bug Fixes
- fixed bot cold start issues with slow response time
- bug where lfg bot removed thread link after game start. Added delay to avoid overwriting link
- removed 6hr cutoff from game schedule so that delayed games still appear

## [1.13.2] - 2026-8-8 Rootelo Rankings

### New Features
- Root elo rankings pulled from Rootelo
- Elo Ranking displayed in the stats section of the profile page
- Duplicate Factions in the Forge so you can make changes without losing an old design
- new /card command for the discord bot to lookup cards
- Added import/export to player roster for Series and Stages

### Improvements
- Auto de-select winner if a score less than 30 is recorded
- Cleaned up and improved the mark stable/testing pages
- Auto capitalize first letter of Faction names in the Forge on mobile
- Note in the Forge Style Guide about faction name conventions
- MatchAPI filter for tournaments now filters includes secondary tournaments as well as the primary
- added ELO rank to /stats command when filtering for player and a series with an ELO System
- Improved link at bottom of /help command
- Improved bot requests to cut out unneccessary work
- Added postgres connection age so workers can reuse connection
- Improved profile settings page layout

### Bug Fixes
- Posts marked as stable trigger discord notifications opted in users
- Fixed some static image links with cache busting
- LFG thread creation bug fixes
- Moved async tasks on game save to on commit instead of within transaction
- Strenghtened robots.txt restrictions
- 404 on overflow pagination
- Update on login no longer synchronous to prevent stalling
- fix slow related animals page

### Breaking Changes
- MatchAPI `tournament` field now returns a list of tournaments the game counts in instead of just the primary tournament

## [1.13.1] - 2026-8-4 Post Moderators

### New Features
- Designer of a post can now set Moderators for their post. Moderators have full edit access without design credit.

### Bug Fixes
- Co-designers promoted to Editor role on addition without needing their own Posts on the site
- co-designers can edit and create translations for their factions
- co-designers can edit and create faqs for their factions
- co-designers can edit and create components for their factions

### Breaking Changes
- Match API `player` field now returns player's slug instead of discord username

## [1.13.0] - 2026-8-2 August Improvements

### New Features
- Portuguese added to the Forge
- New Match API `elo-systems` field that returns `{name, slug, season}` for each applicable system
- Elo systems can be assigned to a series. Eligible games expose their elo systems (and are filterable) in the game API
- Elo seasons can be created to signify a hard or soft reset date
- RootELO designation for external Elo rating
- Option for future Local Elo rating engines to compute player ranking on schedule
- Can now layer the character image on the Faction Board back behind the how to play text in the Forge

### Improvements
- Auto select winner if a score greater than 30 is recorded
- Can no longer edit components from the Post Detail page (cleans up layout)
- Record game tile added to Faction Settings page
- Rejected factions are shown alongside submitted factions on a user's profile
- Reason for rejection now shown on the Faction's status page
- Game Detail page uses Series name for meta if no nickname exists
- Added starting leader to MatchAPI
- Added sub items to the mobile menu for faster navigation
- Bot Commands are now whitelisted so each guild can choose which commands they want
- LFG command doesn't prompt for tag if multiple options don't exist
- How to Play text scales down to size 6 in the Forge for faction backs when necessary
- in game detail page overlay faction icon on score track and corresponding dominance cards

### Bug Fixes
- Submit game preview ignores leading zeros
- Strenghtened the dismiss process for notifications
- Added final=True filter to user games context processor count to match the number displayed on the my games page
- Added response timeout to discord services
- Fixed discord guild duplication in Series form dropdown
- Submitting a faction from the Forge now validates name uniqueness

### Breaking Changes
- Match API `tournament` field now returns `{display, series, stage, round}` display string and slugs instead of only a display string

## [1.12.19] - 2026-7-23 Better RDB Bots
This update fills out the bot functionality and adds more complex features for the bot

### New Features
- Manage Guilds page for Guild Moderators
- LFG Roles can be assigned to guilds
- Manage Guild page for Admin and Guild Mods
- /draft command for building a quick draft
- /random command for generating random selections
- Databot info page to add bot to server
- Guilds an users can be blacklisted from Bot use if they are found to be abusing or misusing it
- beta version of /lfg command

### Improvements
- Guilds can now be assigned Moderators (can add invite, assign mods, add LFG roles)
- Clearer Discord Notification Settings page

### Bug Fixes
- updated dependencies

## [1.12.18] - 2026-7-20 Rootelo Links

### New Features
- dwd/profile/mrmirz-4412 redirects to profile/mrmirz
- rejected posts are no longer deleted and display rejection notice for resubmission guidance
- Option to be notified for new posts and when a post is marked as stable

### Improvements
- profile and post name on detail pages now wraps and dynamically resizes
- removed logged in check when viewing profiles
- added cannonical dwd username field from the RDL API
- added cached winrates by platform
- /stats command shows threshold and defaults to official factions only
- RDL import now uses player api to get discord name instead of guessing

### Bug Fixes
- profile detail page was crashing blank box score chart due to rename
- message for submitted posts should now always link to the pending submittal page
- discarded captain no longer cleared when editing a game
- Leaderboard now reliably uses cached values when blank queries are given
- added command to fix dwd usernames

## [1.12.17] - 2026-7-16 More RTM Feedback

### New Features
- My Scheduled Matches page available from the profile dropdown
- Box Score draft auto saved by browser. Prompted to restore when editing/creating game

### Improvements
- Starting leader and selected VB () block appears on one line if wrapping is required
- Tournament box score requirement only requires box score on final submit
- Deleting a game deletes the associated box scores
- Can now delete games directly from the game edit page
- Increased the max ability bar height in the Forge
- Added game's vod link to the matches page

### Bug Fixes
- Send responses to stage sends only responses not all tournament players
- Bracket tab is labeled Matches when at final child (don't know how else to say it)
- Theme editor should no longer lose changes when saving

## [1.12.16] - 2026-7-09 RTM Feedback

### New Features
- Modals added to record game buttons (Submit, Save, Cancel, Delete)

### Improvements
- Starting leader icon displayed on Game Detail page
- Captain icon replaces captain title for selected and undrafted captains on Game Detail Page (saves space)
- caching series games and player counts instead of annotating
- Added "Loading" above spinner to make the animation more clear
- Renamed scorecards to box scores

## [1.12.15] - 2026-7-08 Leaders

### New Features
- Added leaders to game form

### Improvements
- /stats hides winrate and wins when it doesn't make sense
- /stats uses cached winrates when no parameters are supplied
- Added status icon to featured Posts on the homepage

## [1.12.14] - 2026-7-07 A New Home

### New Features
- New home page

### Improvements
- Slightly improved About page
- Forge limits renders to 3 users at a time
- Games recorded for a Series can be edited by recorder for 1 day after submission
- /stats command gives top 5 factions and top 5 players with at least 2 games

### Bug Fixes
- Matches in Guild access Series can only be recorded by participants and moderators
- /stats command correctly counts games without duplicates

## [1.12.13] - 2026-7-05 Dupe Bug

### Bug Fixes
- submit scheduled game twice duplicated players
- /upcoming uses seated players instead of grouped players
- added 30 min grace period to upcoming results

## [1.12.12] - 2026-7-03 Box Scores

### New Features
- option to require box score on Series game submission
- box score on game detail page
- record game from the schedule page (suggested by MrDrouf)

### Improvements
- Primary leaderboard page uses model winrates instead of calculated winrates for faster loading
- pdf engine scales user submitted images when rendering
- move scorecard backend to json for simplicity
- scorecard detail page improvements

### Bug Fixes
- box scores with blank cells count as the value of the previous turn
- Blank Dominance box scores fill in to match game's ending turn
- submitted games page scroll bug
- static image path errors in dev
- /upcoming bot command populates players correctly

## [1.12.11] - 2026-7-01 Scorecard Grid

### New Features
- New scorecard grid to record turn by turn score in the game form

### Improvements
- Get display name from WW
- AllAuth consent should be a one time approval

### Bug Fixes
- Merging players didn't merge their stage membership
- Get display name from WW on login
- width for extra rounds form
- show assets field error on series create
- If series recording access is GUILD any guild members can be added to game
- Validation failed when recording non registered guild member

## [1.12.10] - 2026-6-30 Small Bugs Need Squashing Too

### Bug Fixes
- fixed spelling of demagogue
- selecting DWD from record match page filters factions etc
- Hide hamburger on mobile when search bar expands
- Finally remove white line from universal search results when no results

## [1.12.9] - 2026-6-29 Game Form Improvements

### New Features
- New options when recording games:
- Brazen Demogogue when Dominance played
- Selected Captains
- Discarded Captain when Knaves selected
- Undrafted Captains when Knaves undrafted
- Page for games played with specific captain
- Next Scheduled Match in header dropdown

### Improvements
- Added spinner when filtering games
- Auto fill video link from scheduled match
- Better header for mobile
- Cleaner record game layout

### Bug Fixes
- When viewing the series bracket clicking on a stage without any rounds brings you to the match page instead of the bracket page

## [1.12.8] - 2026-6-26 RTM Bug Hunting

### New Features
- Scheduled match page accessed from bracket
- Add game to additional Series on game detail page

### Improvements
- merge profile admin command improvements
- /upcoming command no longer requires series
- a matches streaming link now shows on the game detail page if no video link is provided
- display name shown in survey results export
- Survey back button now links to SurveyHome/Series/Stage/Post depending on origin
- non discord login page styling improvements

### Bug Fixes
- Reference to PlayerGroup.VideoPlatformChoices cleaned up
- Faction icons appear on completed games on bracket page 
- auto-enroll registration adds respondents to stage as well as series
- static inline images display bug found by Blaise

## [1.12.7] - 2026-6-24 Bot Improvements

### New Features
- /upcoming bot command for scheduled games
- /help bot command for summary of bots

### Improvements
- simplified and improved /law command
- choose link and/or image for search commands
- video link for Games (Twitch or Youtube)
- renamed Workshop tab to Community Resources and removed add button

## [1.12.6] - 2026-6-22 RTM Optimizations

### New Features
- New bot commands with auto fill
- Law of Root bot command
- Host option to view Series as X (moderator, player, logged out)
- Register for Series button displayed on top right of Series page when available

### Improvements
- added display as dropdown to multiple choice questions
- New game button on series page improved 
- Hide tabs on tournament
- Hide asset list on tournament
- Field for Rules Link added to tournament
- Series record status = registered disables round auto complete
- Static files now refresh cache on change with ManifestStaticFilesStorage
- New factions require BGG post or Discord Thread on submittal
- Added AI generated Art field
- Better links on admin messages
- Added rules link to registration surveys
- Surveys check temporary guild membership when user takes survey
- Option to auto enroll registration responses to Series
- improvements to game detail page

### Bug Fixes
- allow other option populates correctly when loading from template
- Adding a new match reopens a Series Round
- Forge editor no longer returns a 403 when deleting steps after logging back in (CSRF token now read fresh per request)
- Translations for submitted factions no longer show in universal search

## [1.12.5] - 2026-6-18 App Features

### New Features
- Added PWA support - Internet connection still required
- Generate API key from profile for downloading game data
- Schedule matches for a series without grouping players
- Option to download survey responses as csv file
- Discord bot for requested DMs

### Improvements
- Games show as columns on wide screens to save space
- Removed confirmation dialogue when adding unregistered players to stages
- New card in Faction settings to view the faction in the Forge if linked
- Tournament Stages can now enable rounds independent of the Tournament
- Reorganized Tournament settings pages
- Record game access for Moderators/Scheduled/Registered Players for Series

### Bug Fixes
- Expansion image bug where the image could be unintentionally deleted
- Faction header image now includes cache busting on detail page (thanks Tricholome). Cache intentionally does not update on list results for now.
- Small icons for factions now has cache busting
- Bug where games could show up twice in list views
- Hirelings other_side image now has cache busting and respects language
- Series player count limit bug restricting when null
- Can no longer register a player in game of restricted series

## [1.12.4] - 2026-5-26 Forge Sync

### New Features
- Link Forge Faction with your existing Faction
- Submit your Forge Faction to the Database
- Sync your Forge Faction with your linked or submitted Faction
- Unlink your Faction so that you can link it with another

### Bug Fixes
- Paragraph height bug found by Blaise

## [1.12.3] - 2026-5-13 Forging Cards

### New Features
- Added Decks to Factions in the Forge
- Added description text to Legends
- Decks & Cards added to TTS JSON
- Decks & Cards added to PDF PNP

### Improvements
- Faction Markers spawn in TTS
- Single step phases partially indent
- Tweaked ability/lore width allocations
- Improved the curves oddly spaced card action arrows

### Bug Fixes
- Inline icons in ability text are a little smaller

## [1.12.2] - 2026-5-10 More Forge Tuning

### New Features
- Adset card added to TTS json download
- Crafted improvements tile added to TTS json
- Double sided Pieces on Board Back
- Tokens and Buildings added to TTS json
- Added VP and Relationship Markers
- Scale Image on back of Faction Board

### Improvements
- Delete button for Forged Factions
- Stable piece images 
- Replaced crafted items svg with dynamicly created box
- Dynamic min width for attribute bars
- Soft warning if name in Forge conflicts with existing faction
- Pieces snap to matching tracks
- Added French and Spanish
- Added quantity limits to most elements
- Forge How-To Table of contents

### Bug Fixes
- Piece name field is now optional
- Fixed (none) text to be black and standard font
- Adset number and text alignment adjusted
- Lock faction board after 1.5 sec in TTS to work around floating boards
- Fixed crafted improvements snap points
- SVG for 6+ not using faction color
- Track title centered over track instead of container
- Card actions indent fixed so that it doesn't overflow left
- Survey home page responsiveness when logged in
- PDF Engine memory improvements

## [1.12.1] - 2026-5-05 Forge-Tuning

### New Features
- Download Front, Back or Adset Card as PDF layers to easily edit in gimp or other programs
- Added counter option to Cardboard Track
- Included Decree Board for TTS json

### Improvements
- Added optional visibility screen behind card piles for better text legibility
- Added secondary faction color for when primary is not legible against white or tan
- Background color layered behind background image when image is partially translucent
- Color options for boxes and card piles
- Theme text and ability text dynamic sizing improvements
- Added text overlay option for Tracks
- Boxes are more dynamically chosen to reduce stretching
- Rich text editor for Track Row headers

### Bug Fixes
- Padding above single step with small text and icon increased
- Vertically center icons on header rows
- Enforce Card Pile, Custom Icon and Character image limits
- Image previews update after download

## [1.12.0] - 2026-5-01 Faction Forge
The Faction Forge is a new addition to the Root Database. It allows users to build their own faction boards from scratch. Write in your abilities, actions and turn steps to create the board. Fine tune the layout with the layout editor. Then download as an image file, high res PDF or TTS object. Thank you to my beta testers KingLuigiNL, verti and davee_39 who helped me work out some issues and gave great suggestions.

### New Features
- Create Forged Factions in the Forge
- Build Faction Board Front and Back as well as Adset Card
- Layout Editor for Faction Board
- Print to PDF
- Print to WebP Image
- Download as .json TTS File
- How to Page
- Style Guide

## [1.11.2] - 2026-4-08 Theme Admin

### New Features
- Admin theme editor UI

### Bug Fixes
- Fixed bug with no theme background causing missing pattern error

## [1.11.1] - 2026-4-04 Survey and Series Bugs
Of course there are bugs...

### New Features
- Tournament advancement page for moderators to manage players between stages

### Improvements
- Warning before regenerating or clearing Tournament groups
- Deck editor save button is disabled and grey to show when no changes have been made
- Added video and discord thread links to scheduled matches
- Advancement page for Tournament organizers. Advance or Eliminate players between stages.

### Bug Fixes
- Profile and Changelog slug create functions
- Match winners recalculated on game edit
- Auto-add tournament players to open stages or all stages if stages not used
- When creating a new stage the user's provided Round name is used instead of Round 1
- Groups are only availble after group generation
- Fixed game total not displaying correctly on Series overview due to old model structure
- Fixed add deck form saving the wrong inputs if multiple forms present
- URL for Rounds that don't use Stages will direct to the correct page
- RDL bug when creating new round for new season
- Visual bug on post approval page when on mobile
- RDL import was using date_registered insted of date_closed for game date. Pre-registered games would display the wrong day
- Expansion images now save correctly


## [1.11.0] - 2026-3-27 A Series of Surveys & Scorecards
This update adds Surveys to the Workshop! Users can also create their own Series for their game group or host a tournament. Scorecards now have a new more user friendly design and games can be edited or deleted after submission. Thank you to safailla and trippingrannys for their suggestions that went into this update.

### New Features
- Surveys (Multiple Choice, Multiple Selection, Open Ended, Yes/No, Scale, Ranking, Availability, Time, Date)
- Surveys can be used as tournament registration forms
- Public, Private, and Discord Guild locked Surveys
- Survey History to view your responses and past surveys
- Send survey responses to a tournament and create groups of players from the responses based on availability questions
- Rearange player turn order in the record game form
- Edit submitted and finalized games
- Add Discord Guilds to Surveys or Tournaments to require guild membership for participation
- Added the ability to link cards to FAQs as reference

### Improvements
- Changelog page now selects the most recent update or scrolls to the selected update
- Discord Guild invite requests now display average response time.
- Leaderboard filter updates url for easier sharing
- Using Celery for Discord status updates
- Scorecards have a more modern look and improved UI
- Improved Series' Asset and Player managment pages
- Option to add Tournament Moderators
- Cleaned up the 404 and 403 pages
- Removed based on Faction (if one exists) from the Stable Status page
- Improved games queryset loading
- RDL now uses new Tournament > Stage > Round format for API
- RDL game import now uses the Match API Token
- Filter games and leaderboards by date range

### Bug Fixes
- Clicking on a link to a Law now respects the user's Reduce Motion preferences
- It is now possible to delete turns from an existing Scorecard
- Fixed bug with RDL player names importing incorrectly
- Fixed modal bug on Guild invite approval form
- RDL cleanup bug that could delete all RDL games fixed
- Fixed bug where new card could be added multiple times by clicking save button repeatedly


## [1.10.2] - 2026-1-14 Battlefield Unification
The Battlefield now has a new tab structure to quickly navigate between games, leaderboards, series and your submitted games. A similar tab structure is added to the Workshop.

### New Features
- Tab view for the Battlefield
- Tab view for the Workshop
- Submitted games page for logged in users

### Improvements
- Universal game filter form used across the site
- Updated feedback form styling
- Added copy link button to card images
- More modern onboarding pages

### Bug Fixes
- Fixed meta issues for Status and Component Games page
- Update button showing for games with no recorder (imported games)
- Leaderboard table overflow on small screens

## [1.10.1] - 2026-1-13 Admin & Notifications
This update brings some bug fixes and admin improvements. Admins now have a page to approve Posts and a page to approve Discord Server requests. These admin actions will send a dismissable notification to the user.

### New Features
- Admin pending posts widget and management system
- UserNotification system for persistent user alerts
- Post approval/rejection workflow with user notifications
- Guild invite approval/rejection notifications with moderator messages
- Pending posts review page with modal-based interface
- Register New Designer - Add new designers directly from the Post form when searching in Designer, Co-Designer, or Artist fields

### Improvements
- Auto-dismiss notifications when clicking View link
- Notifications display in alert bars across all pages
- Post approval changes status to Development
- Admin dashboard shows count of pending submitted posts
- Moved from Bootstrap 4 to Bootstrap 5

### Bug Fixes
- Broken Clockwork Factions links
- Knaves Advanced Search Title showing as Vagabond
- Submittal message showing on Stable faction form
- Submitted posts could be edited before being approved
- Submitted posts could not be edited by new users after approval
- JS fixes when unable to display scorecard data

## [1.10.0] - 2026-1-9 Happy New Year!

Users can now submit new Factions to the website! Submitted Factions will need to be reviewed by an admin before they are made public. Knave Captains - starting items and abilities can now be added to Vagabonds. Users can also add detailed card images for their Faction's cards.

### New Features
- Knave Captains
- Linked Law entries for Vagabonds and Maps to Component page
- Decks and Cards
- Changelog
- Designers can now allow co-designers to make changes
- Logged in users can submit posts for approval
- Add player names to submitted games

### Improvements
- Component urls are more strict (factions/autumn will not pull up Autumn Map)
- Validation on Component forms
- Dominance Card Image to Scorecards
- Certain image urls are now stable addresses with timestamps for caching
- Recent posts dropdown now includes all posts you can edit (designer or co-designer with edit authorized)
- Added Faction board back to Clockwork Factions
- Captains tab added to Advanced Search
- Register new players more easily during Game submission

### Bug Fixes
- Designer names display properly in Universal Search
- Spacing on Register Player form
- Universal Search htmx response error on Record Game page
- FAQ Post Title and Reference Laws causing extra DB queries
- Co-designers now update on save
- Clockwork only games will now display as Playtests
- Users imported from RDL without standard +0000 are standardized
- Fixed RDL imports to include Undrafted VB, Landmarks and Hirelings

### Known Issues
- Unable to remove turns on Scorecard once saved
- Games page slow to load


## [1.9.3] - 2025-12-7 Co-Designers

Factions can now list co-designers.

### New Features
- Added co-designers for Posts
- Versions added to Post Page

### Improvements
- Linebreaks for FAQs

### Bug Fixes
- Display Name bug on login


## [1.9.2] - 2025-11-29 Expansion Laws

Expansions now have links to all related Laws and FAQs in one place.

### New Features
- Added Law and FAQ to Expansions
- Added French Root invite when logged in
- Copy law text button

### Improvements
- Expansion page improvements


## [1.9.1] - 2025-11-1 Rules

Law updates are now pulled from Leder Rules Library automatically to keep the Law in sync.

### New Features
- Added Rules Files for Laws
- Sync Avatar with Discord
- Filter FAQs by Official/Fan

### Improvements
- Advanced Search improvements
- Added Law and FAQ tabs to header
- Improved Law Search
- Added feedback links for Laws and FAQs

### Bug Fixes
- Limit game nicknames to 50 characters


## [1.9.0] - 2025-10-19 Root Digital League

Games recorded in the Root Digital Leage website are now imported periodically.

### New Features
- Added Celery and Celery Beat for tasks
- Added RDL Game imports with Pliskin's Match API

### Improvements
- Advanced Search Improvements
- Discord Webhook for Automations


## [1.8.1] - 2025-9-29 Advanced Fixes

### New Features
- More filters for Advanced Search

### Improvements
- Advanced Search meta for link sharing
- Advanced Search formatting improvements

### Bug Fixes
- Integer error in Advanced Search


## [1.8.0] - 2025-9-25 Advanced Search

### New Features
- Advanced Search Pages

### Improvements
- River Clearings, Building Slots and Ruins added to Maps

### Bug Fixes
- Tournament player count fix

## [1.7.4] - 2025-8-19 Newcomers

### Improvements
- Added law icons for new factions
- Tournament meta data and picture added


## [1.7.3] - 2025-7-21 Into the Forest

### New Features
- Forests added for Maps
- Added German
- Language specific links for PNP and TTS

### Improvements
- Added wrappable text for long links

### Bug Fixes
- Removed Clockwork from faction leaderboard
- Added ID to post sorting to prevent duplicates


## [1.7.2] - 2025-6-18 Seyria Prep

### New Features
- Yaml upload for Laws
- Download Law as Yaml file

### Improvements
- Added plain text for Law Title and Description
- Changed small caps to ** and italics to _ to match Seyria yaml
- Uploaded Weird Root playtest data


## [1.7.1] - 2025-5-27 Law Links

### New Features
- Link to faction by clicking Faction icon in Law
- Copy link button added to Law
- Table of Contents for Law
- Reference laws added to FAQs
- Edit and Delete page for Laws
- Added Laws to Universal Search

### Improvements
- Added meta to Law pages
- Added ability to mark laws as private for in progress laws

### Bug Fixes
- Law formatting
- Reworked how languages apply to laws
- Smallcaps fix

## [1.7.0] - 2025-5-23 The Law of Root

### New Features
- Added Laws
- Added FAQs

### Bug Fixes
- Animal match updated for animals with "and" in name

## [1.6.3] - 2025-4-29 Kyle Ferrin

### New Features
- Added Kyle Ferrin as a separate field so that he can be credited
- Record game from tournament page if you are registered
- Rootjam link added

### Improvements
- Status page shows images for official Factions, Decks and Maps
- Filter games by Official components only
- Vagabond lists other pieces

### Bug Fixes
- Error display for Post forms


## [1.6.2] - 2025-4-24 Artwork makes the Heart Work

### New Features
- Original Artwork by Tin (the Foil)


## [1.6.1] - 2025-4-19 Small Fixes

### New Features
- In Progress page for Games and Scorecards
- Added Russian and Dutch
- Click image to view full screen
- Added Holiday Themes

### Improvements
- Stable check improvements
- Translated title shown on Leaderboards

### Bug Fixes
- Added missing static tags
- Typo in small translation board

## [1.6.0] - 2025-4-5 Translations

### New Features
- Added translations
- Added French Root links

### Improvements
- Home page improvements
- Select date when recording game
- Moved to Postgres database

### Bug Fixes
- Game form issue with blank form
- Scorecard average calculation adjusted
- Leaderboard fixes

## [1.5.0] - 2025-3-12 The Themes

### New Features
- Themes added
- Background images
- New homepage
- Status page for components
- Color Groups added for finding all components of a color
- Website Footer

### Improvements
- Recaptcha added for Feedback form
- Searching Vagabond added while loading
- Pieces added to Universal Search

### Bug Fixes
- Fixed player name on player game page

## [1.4.1] - 2025-2-16 Clean Animations

### New Features
- Faction specific Dominance conditions added
- Added recent posts to header dropdown
- Edit game nickname and notes after submission
- Feedback form added

### Improvements
- Added colored underline for Faction cards
- Added hidden descriptions for Component cards
- Report button added to games, factions and users
- Luminari added for titles
- Faction stats redesigned to mimic faction board

### Bug Fixes
- Pinning resources bugs

## [1.4.0] - 2025-2-11 Universal Search

### New Features
- New Universal Search in header
- send_discord_message webhook added

### Improvements
- Leaderboard improvements
- Tournaments improvements


## [1.3.4] - 2025-1-31 Discord Meta

### New Features
- Added meta data for Discord Sharing

### Improvements
- Resource serach page improvements
- Expansion Images
- Fixed HTTPS certificate


## [1.3.3] - 2025-1-15 Color Changes

### Improvements
- Moved color field to Post
- Generic points added to Scorecard
- Player not required for recording games

### Bug Fixes
- Stable status no longer removed when editing
- Save progress button on game form
- Link Scorecard bug with in progress games
- Scorecard nickname bug

## [1.3.2] - 2025-1-9 Thank you Next Scorecard

### New Features
- Added button for Next and Previous Scorecard

### Improvements
- Button Spacing
- Input options for scorecards
- Negative numbers on Scorecards
- Icon category for Resources


## [1.3.1] - 2025-1-2 Resourceful Fixes

### New Features
- Save In Process Games

### Improvements
- Added images for Component links (BGG, TTS, LG)
- Added resources to profiles

### Bug Fixes
- Edit button when logged out
- Max Characters on Category
- Onboard page error

## [1.3.0] - 2024-12-31 PNP Assets

### New Features
- PNP Assets for community links

### Improvements
- Login no longer required to view most pages

## [1.2.3] - 2024-12-28 Stablilty

### New Features
- Stability Check function for Posts
- First user login

### Improvements
- Page Titles
- requirements.txt
- Split out LG Link from WW Link
- Reach and Faction Type Added to Search

### Bug Fixes
- Game Filter Queryset
- Logged out user error

## [1.2.2] - 2024-12-27 Django Rest Framework

### New Features
- Adding Django Rest
- Line Charts for turn by turn game data
- Pie Charts for point categories


## [1.2.1] - 2024-12-25 Christmas Party

### New Features
- Onboarding page
- Player stats page

### Improvements
- Prefetch to reduce database load
- Scorecard linking

### Bug Fixes
- Coalition restrictions for Tournaments

## [1.2.0] - 2024-12-15 Tournaments 

### New Features
- Tournaments added
- Tournament and Round pages

### Improvements
- Dominance added to Scorecards
- Profile filter for Fan Content
- Game tile links directly to Game page

## [1.1.4] - 2024-12-13 Going Live!

### New Features
- Server online

### Known Issues
- Media display issues
- Empty [] displaying in forms

## [1.1.3] - 2024-12-12 Leaderboards

### New Features
- Added Component Leaderboards

### Improvements
- Pieces combined to one model


## [1.1.2] - 2024-12-6 Scorecards

### New Features
- Scorecards and Turns added
- Assign Scorecards to Efforts

### Improvements
- Search by designer or component type

## [1.1.1] - 2024-12-1 Game Form

### New Features
- Register Player form added to Record Game
- Game submission form

### Improvements
- Special Dominance options based on Deck
- Coalition list dynamically created


## [1.1.0] - 2024-11-18 AllAuth

### New Features
- Discord AllAuth for login
- User comments for games and posts
- User bookmarks for games
- User groups Unregistered, Discord Members, Designers and Admin


## [1.0.3] - 2024-11-12 Game Filters

### New Features
- New Game Filter
- Admin Merge Profiles

### Improvements
- Game Page pagination
- Component Detail Page improvements

### Bug Fixes
- Fixed games list not showing all games


## [1.0.2] - 2024-11-07 Profiling

### New Features
- Added profiles to own Posts and participate in games

### Improvements
- Moved files to AWS S3

### Bug Fixes
- Delete, View, Cancel buttons


## [1.0.1] - 2024-10-28 The Games Afoot

### New Features
- Games Homepage

### Improvements
- Import posts from RDB Spreadsheet
- Import games from RDL Spreadsheet

## [1.0.0] - 2024-10-18 The Root Database

### New Features
- Django prototype website
- Search bar

## [0.1.0] - 2024-10-12 Flask App Prototype

### New Features
- Flask prototype website
- List of Posts

## [0.0.1] - 2024-9-18 Google Sheets Prototype

### New Features
- Tabs for Faction, Vagabonds, Maps, Decks, Hirelings and Landmarks
- Filter by Designer, Name, Reach, Type