from shop.cart import Cart
from shop.ledger import Ledger


def checkout(cart: Cart, ledger: Ledger, customer: str) -> str:
    ledger.add(cart.total())
    return customer.strip()
