"""Account administration from the command line (first admin, emergencies).

  python manage.py create-admin --email chef@genae.fr --name "Prénom Nom" [--prod]
  python manage.py list-users [--prod]
  python manage.py reset-password --email someone@genae.fr [--prod]

Without --prod it works on the local "dev_" collections; with --prod on the live data.
New / reset accounts get a temporary password that must be changed at first login.
"""
import argparse
import os
import sys

from dotenv import load_dotenv

load_dotenv()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["create-admin", "list-users", "reset-password"])
    p.add_argument("--email")
    p.add_argument("--name")
    p.add_argument("--prod", action="store_true", help="act on production data (no collection prefix)")
    a = p.parse_args()

    import db
    if a.prod:
        db.PREFIX = ""
    import auth

    print(f"[données : {'PRODUCTION' if db.PREFIX == '' else 'locales (' + db.PREFIX + '*)'}]")
    try:
        if a.command == "create-admin":
            if not a.email or not a.name:
                sys.exit("--email et --name sont obligatoires")
            user, temp = auth.create_user(a.name, a.email, "admin")
            print(f"Administrateur créé : {user['name']} <{user['email']}>")
            print(f"Mot de passe temporaire (à changer à la 1re connexion) : {temp}")
        elif a.command == "list-users":
            for u in auth.list_users():
                state = "actif" if u["active"] else "désactivé"
                print(f"- {u['name']:<25} {u['email']:<35} {u['role']:<7} {state}  dernière connexion : {u['last_login_at'] or '—'}")
        elif a.command == "reset-password":
            user = auth.find_by_email(a.email or "")
            if not user:
                sys.exit("Utilisateur introuvable")
            print(f"Nouveau mot de passe temporaire pour {user['email']} : {auth.reset_password(user['id'])}")
    except auth.AuthError as e:
        sys.exit(f"Erreur : {e.message}")


if __name__ == "__main__":
    main()
