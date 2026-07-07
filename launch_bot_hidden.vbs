' Lanceur invisible du Market Agent.
' Demarre launch_bot.bat en fenetre cachee (parametre 0 = fenetre invisible).
' Le bot tourne normalement, simplement sans fenetre CMD noire a l'ecran.
CreateObject("Wscript.Shell").Run "cmd /c ""C:\Users\maxim\market_agent\launch_bot.bat""", 0, False
