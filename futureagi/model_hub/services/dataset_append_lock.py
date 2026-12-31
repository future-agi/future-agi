def lock_dataset_for_append(datasets, dataset_id):
    return (
        datasets.select_for_update(of=("self",), no_key=True)
        .filter(id=dataset_id)
        .first()
    )
