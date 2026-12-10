# Terminal GIF of the offline demo. Requires vhs: https://github.com/charmbracelet/vhs
#   vhs docs/demo.tape   ->  docs/media/demo.gif
Output docs/media/demo.gif
Set FontSize 13
Set Width 1500
Set Height 900
Set Theme "Catppuccin Mocha"
Set TypingSpeed 40ms

Type "python -m twoway_sync demo --pause 2.2"
Sleep 400ms
Enter
Sleep 75s
