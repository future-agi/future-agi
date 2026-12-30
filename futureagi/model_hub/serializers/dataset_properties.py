from rest_framework import serializers

from model_hub.models import DatasetProperties


class DatasetPropertiesListSerializer(serializers.ModelSerializer):
    class Meta:
        model = DatasetProperties
        fields = ("id", "name")


class DatasetPropertiesDetailsSerializer(serializers.ModelSerializer):
    class Meta:
        model = DatasetProperties
        fields = ("id", "name", "datatype", "values")


class DatasetProperty(serializers.ModelSerializer):
    class Meta:
        model = DatasetProperties
        fields = ("name", "id", "explanation", "created_at")


class Dataset(serializers.ModelSerializer):
    class Meta:
        model = DatasetProperties
        fields = (
            "environment",
            "version",
        )
