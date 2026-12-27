"""Vérification de buggy_moyenne.py : `python test_buggy_moyenne.py` doit afficher OK."""
from buggy_moyenne import moyenne


def main():
    cas = [([12, 15, 9], 12.0), ([10, 20], 15.0), ([8], 8.0), ([1, 2, 3, 4], 2.5)]
    for notes, attendu in cas:
        obtenu = moyenne(notes)
        assert obtenu == attendu, f"{notes}: obtenu {obtenu}, attendu {attendu}"
    print("OK : moyenne correcte")


if __name__ == "__main__":
    main()
