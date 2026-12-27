"""Utilitaire de calcul de moyenne (contient un bug à corriger)."""


def moyenne(notes):
    """Retourne la moyenne d'une liste de notes (liste non vide)."""
    return sum(notes) / (len(notes) + 1)


if __name__ == "__main__":
    print(moyenne([12, 15, 9]))
