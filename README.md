# Overlay OBS des succès Steam

Le programme doit tourner sur l'ordinateur où se trouve OBS. Il faut Python 3.9 ou plus récent.

## 1. Configurer

En haut de `steam_overlay.py` :

| Variable | Valeur |
| --- | --- |
| `STEAM_API_KEY` | Clé à créer sur <https://steamcommunity.com/dev/apikey>. Elle est secrète : ne montrez pas le fichier en stream. |
| `STEAM_ID` | SteamID64, 17 chiffres. Il est affiché dans Steam, page « Détails du compte ». |
| `CHECK_INTERVAL` | Secondes entre deux vérifications (15 par défaut, 5 minimum). |
| `PORT` | 5000 par défaut. **Sur macOS, AirPlay occupe souvent ce port : mettez 5001**, ou désactivez le récepteur AirPlay. Adaptez alors les adresses ci-dessous. |
| `LANG` | Langue des succès : `french`, `english`, etc. |

Dans Steam, *Profil > Modifier le profil > Confidentialité* : mettez « Mon profil » et « Détails des jeux » sur **Public**.

## 2. Installer et lancer

Placez-vous dans le dossier du programme.

### Windows

```bat
py -m pip install -r requirements.txt
py steam_overlay.py
```

Si tout va bien, arrêtez avec Ctrl+C puis relancez sans console :

```bat
pyw steam_overlay.py
```

- **Au démarrage de Windows** : Win+R, `shell:startup`, puis créez-y un raccourci vers `pyw "C:\chemin\steam_overlay.py"`.
- **Arrêter** : Gestionnaire des tâches, terminez le processus Python (`pythonw.exe` ou `pyw.exe`).

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python steam_overlay.py
```

Si tout va bien, arrêtez avec Ctrl+C puis relancez en arrière-plan :

```bash
nohup .venv/bin/python steam_overlay.py >/dev/null 2>&1 &
```

Arrêter :

```bash
pkill -f steam_overlay.py
```

Sans console, les messages sont dans `steam_overlay.log`, à côté du script.

## 3. Ajouter l'overlay dans OBS

1. Lancez le programme **avant** OBS.
2. *Sources > + > Navigateur*.
3. URL : `http://localhost:5000`, largeur **350**, hauteur **190**.
4. Cochez « Actualiser le navigateur lorsque la scène devient active » : la page se rechargera si OBS a été ouvert trop tôt.
5. Ouvrez `http://localhost:5000/control` et cliquez sur **Tester l'animation**.

## Choisir le jeu

Sur `http://localhost:5000/control` :

- **Auto** suit le jeu lancé sur Steam. C'est le mode actif à chaque démarrage.
- **Manuel** suit le jeu choisi dans votre liste, ou par AppID ou lien de la boutique.

## Bon à savoir

- **Délai** : un succès apparaît après la mise à jour côté Steam, plus `CHECK_INTERVAL` au maximum. Steam ne garantit pas de délai, et certains jeux n'envoient leurs succès qu'en fin de partie ou à la fermeture.
- **Confidentialité** : si le profil est public mais que « Détails des jeux » est privé, Steam ne signale pas d'erreur : l'overlay affiche simplement « Aucun jeu lancé ». Même effet si vous êtes « Invisible » ou « Hors ligne » dans Steam ; passez alors en Manuel.
- **Premier passage sur un jeu** : les succès déjà débloqués servent de référence et ne sont pas animés.
- **Point orange dans l'overlay** : Steam ou le programme est injoignable, les dernières données connues restent affichées.
- **Quota** : Steam autorise 100 000 appels par jour et par clé. À 15 secondes, le programme en fait environ 11 500 s'il tourne 24 h sur 24.
- **Jeux non-Steam** : leurs succès ne sont pas accessibles.
